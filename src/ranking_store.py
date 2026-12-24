"""Async Manager-only persistence and `_bg_loop`-safe live evaluation for Driver Rankings.

Zero `streamlit` imports and zero `run_async()` calls — safe to execute directly inside
background event loops, headless solvers, and SQLAlchemy 2.0 async transactions (`D-003`,
`D-008`, `D-013`). Every read and write enforces fail-closed Dispatch Manager authorization
via an explicit `auth_context` parameter.
"""

from __future__ import annotations

import logging
import math
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, TypeVar

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import (
    AuthContext,
    AuthorizationError,
    format_manager_actor,
    require_explicit_manager,
    require_manager,
)
from src.database import (
    DriverRankingValueORM,
    DriverRankOverrideORM,
    PerformanceExceptionORM,
    RankingMetricDefinitionORM,
    RankingPolicyConfigORM,
    SamsaraDriverSummaryORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SystemConstraintParamsORM,
    get_db_session,
    init_db,
)
from src.models import (
    DriverProfile,
    get_hub_today,
    normalize_driver_name,
)
from src.performance_models import DateWindow, ScorecardMetricInputsDTO
from src.performance_store import load_scorecard_ranking_inputs_in_session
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
from src.schedule_ledger_store import load_schedule_and_attendance_in_session

if TYPE_CHECKING:
    from src.performance_models import RankingSnapshotDTO
    from src.scorecard_comparison import ScorecardModeComparisonResult

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]

MAX_DRIVER_NAME_LEN: int = 64
MAX_METRIC_KEY_LEN: int = 64
MAX_METRIC_DISPLAY_NAME_LEN: int = 128
_POLICY_WEIGHT_QUANT: Decimal = Decimal("0.0001")

__all__ = [
    "RankingEvaluationInputs",
    "ScorecardDataStateSnapshot",
    "ScorecardModeSwitchResult",
    "SessionFactory",
    "_execute_acknowledge_legacy_review",
    "_execute_activate_scorecard_ranking_inputs",
    "_execute_bulk_upsert_driver_ranking_values",
    "_execute_deactivate_scorecard_ranking_inputs",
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
    "acknowledge_legacy_review",
    "activate_scorecard_ranking_inputs",
    "apply_driver_ranking_value_changes",
    "bulk_upsert_driver_ranking_values",
    "bulk_upsert_ranking_metrics",
    "compute_live_ranking_snapshots_db",
    "deactivate_scorecard_ranking_inputs",
    "delete_driver_rank_override",
    "delete_driver_ranking_value",
    "delete_ranking_metric",
    "get_ranking_policy",
    "list_driver_rank_overrides",
    "list_driver_ranking_values",
    "list_ranking_metrics",
    "load_db_attendance_summaries",
    "load_ranking_inputs_in_session",
    "load_rankings_bundle_db",
    "needs_default_ranking_metrics_seed",
    "run_read_session",
    "seed_default_ranking_metrics",
    "serialize_ranking_policy",
    "shift_sort_key",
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


async def run_read_session(
    fn: Callable[[AsyncSession], Awaitable[_T]],
    *,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> _T:
    """Executes an async read-only callback using an existing session, factory, or DB session."""
    return await _run_read(fn, session=session, session_factory=session_factory)


async def _acquire_d008_system_lock(session: AsyncSession) -> None:
    """Acquires the canonical `D-008` outer lock on `SystemConstraintParamsORM(1)` if present."""
    await session.execute(
        select(SystemConstraintParamsORM)
        .where(SystemConstraintParamsORM.id == 1)
        .with_for_update()
    )


@asynccontextmanager
async def _insert_savepoint(session: AsyncSession) -> AsyncIterator[None]:
    """Uses `begin_nested()` on dialects that emit `BEGIN` before `SAVEPOINT` (e.g. PostgreSQL).

    On SQLite (`aiosqlite` default `isolation_level=""`), emitting `SAVEPOINT` before any DML
    causes `RELEASE SAVEPOINT` to prematurely commit the outer transaction before later writes
    (such as `ranking_snapshots`) execute.
    """
    bind = session.get_bind()
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect_name == "sqlite":
        yield
        return
    async with session.begin_nested():
        yield


async def _append_config_snapshot_in_session(
    session: AsyncSession,
    *,
    cause: str,
    auth_context: AuthContext,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
) -> None:
    """Delegates immutable snapshot creation to `src.ranking_history_store` inside `session`."""
    from src.ranking_history_store import append_ranking_snapshot_in_session

    await append_ranking_snapshot_in_session(
        session,
        cause=cause,
        auth_context=auth_context,
        drivers=drivers,
        as_of_date=as_of_date,
        event_id=event_id,
    )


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
            try:
                result = await fn(db)
                await db.commit()
                return result
            except BaseException:
                await db.rollback()
                raise
    await init_db()
    async with get_db_session() as db:
        try:
            result = await fn(db)
            await db.commit()
            return result
        except BaseException:
            await db.rollback()
            raise


# ==============================================================================
# 2. ORM <-> DOMAIN CONVERTERS & CANONICAL SERIALIZATION HELPERS
# ==============================================================================


def shift_sort_key(shift_type: str) -> tuple[int, str]:
    """Deterministic shift ordering placing Morning before Afternoon."""
    lower = shift_type.strip().lower()
    if lower == "morning":
        return (0, lower)
    if lower == "afternoon":
        return (1, lower)
    return (2, lower)


def serialize_ranking_policy(policy: RankingPolicyConfig) -> dict[str, Any]:
    """Serializes all 19 `RankingPolicyConfig` fields into canonical JSON-safe primitives."""
    return {
        "enabled": policy.enabled,
        "tier1_reliability_threshold": policy.tier1_reliability_threshold,
        "tier2_floor_reliability_pct": policy.tier2_floor_reliability_pct,
        "tardy_weight": policy.tardy_weight,
        "lookback_days": policy.lookback_days,
        "min_scheduled_shifts_for_tier2": policy.min_scheduled_shifts_for_tier2,
        "legacy_review_acknowledged": policy.legacy_review_acknowledged,
        "use_scorecard_ranking_inputs": policy.use_scorecard_ranking_inputs,
        "driving_target_minutes": policy.driving_target_minutes,
        "min_performance_shifts": policy.min_performance_shifts,
        "morning_shift_start_time": policy.morning_shift_start_time.isoformat(
            timespec="seconds"
        ),
        "afternoon_shift_start_time": policy.afternoon_shift_start_time.isoformat(
            timespec="seconds"
        ),
        "shift_midpoint_cutoff_time": policy.shift_midpoint_cutoff_time.isoformat(
            timespec="seconds"
        ),
        "short_shift_display_minutes": policy.short_shift_display_minutes,
        "scorecard_drive_weight": str(
            policy.scorecard_drive_weight.quantize(_POLICY_WEIGHT_QUANT)
        ),
        "scorecard_on_time_weight": str(
            policy.scorecard_on_time_weight.quantize(_POLICY_WEIGHT_QUANT)
        ),
        "scorecard_speed_weight": str(
            policy.scorecard_speed_weight.quantize(_POLICY_WEIGHT_QUANT)
        ),
        "scorecard_target_weight": str(
            policy.scorecard_target_weight.quantize(_POLICY_WEIGHT_QUANT)
        ),
        "scorecard_incomplete_weight": str(
            policy.scorecard_incomplete_weight.quantize(_POLICY_WEIGHT_QUANT)
        ),
    }


def _policy_from_orm(row: RankingPolicyConfigORM) -> RankingPolicyConfig:
    return RankingPolicyConfig(
        enabled=bool(row.enabled),
        tier1_reliability_threshold=float(row.tier1_reliability_threshold),
        tier2_floor_reliability_pct=float(row.tier2_floor_reliability_pct),
        tardy_weight=float(row.tardy_weight),
        lookback_days=int(row.lookback_days),
        min_scheduled_shifts_for_tier2=int(row.min_scheduled_shifts_for_tier2),
        legacy_review_acknowledged=bool(row.legacy_review_acknowledged),
        use_scorecard_ranking_inputs=bool(row.use_scorecard_ranking_inputs),
        driving_target_minutes=int(row.driving_target_minutes),
        min_performance_shifts=int(row.min_performance_shifts),
        morning_shift_start_time=row.morning_shift_start_time,
        afternoon_shift_start_time=row.afternoon_shift_start_time,
        shift_midpoint_cutoff_time=row.shift_midpoint_cutoff_time,
        short_shift_display_minutes=int(row.short_shift_display_minutes),
        scorecard_drive_weight=Decimal(str(row.scorecard_drive_weight)),
        scorecard_on_time_weight=Decimal(str(row.scorecard_on_time_weight)),
        scorecard_speed_weight=Decimal(str(row.scorecard_speed_weight)),
        scorecard_target_weight=Decimal(str(row.scorecard_target_weight)),
        scorecard_incomplete_weight=Decimal(str(row.scorecard_incomplete_weight)),
    )


def _apply_policy_to_orm(
    row: RankingPolicyConfigORM,
    policy: RankingPolicyConfig,
    *,
    actor: str,
    now_utc: datetime,
) -> None:
    """Applies all 19 validated policy fields and audit metadata onto `row`."""
    row.enabled = policy.enabled
    row.tier1_reliability_threshold = policy.tier1_reliability_threshold
    row.tier2_floor_reliability_pct = policy.tier2_floor_reliability_pct
    row.tardy_weight = policy.tardy_weight
    row.lookback_days = policy.lookback_days
    row.min_scheduled_shifts_for_tier2 = policy.min_scheduled_shifts_for_tier2
    row.legacy_review_acknowledged = policy.legacy_review_acknowledged
    row.use_scorecard_ranking_inputs = policy.use_scorecard_ranking_inputs
    row.driving_target_minutes = policy.driving_target_minutes
    row.min_performance_shifts = policy.min_performance_shifts
    row.morning_shift_start_time = policy.morning_shift_start_time
    row.afternoon_shift_start_time = policy.afternoon_shift_start_time
    row.shift_midpoint_cutoff_time = policy.shift_midpoint_cutoff_time
    row.short_shift_display_minutes = policy.short_shift_display_minutes
    row.scorecard_drive_weight = policy.scorecard_drive_weight
    row.scorecard_on_time_weight = policy.scorecard_on_time_weight
    row.scorecard_speed_weight = policy.scorecard_speed_weight
    row.scorecard_target_weight = policy.scorecard_target_weight
    row.scorecard_incomplete_weight = policy.scorecard_incomplete_weight
    row.updated_by = actor
    row.updated_at = now_utc


def _build_policy_orm(
    policy: RankingPolicyConfig,
    *,
    actor: str,
    now_utc: datetime,
) -> RankingPolicyConfigORM:
    row = RankingPolicyConfigORM(id=1)
    _apply_policy_to_orm(row, policy, actor=actor, now_utc=now_utc)
    return row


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
    new_row = _build_policy_orm(
        default_policy,
        actor=format_manager_actor(ctx),
        now_utc=now_utc,
    )
    try:
        async with _insert_savepoint(session):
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
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
) -> RankingPolicyConfig:
    """Row-locks and upserts singleton `ranking_policy_configs(id=1)` with immutable history.

    Acquires the `D-008` outer lock on `SystemConstraintParamsORM(1)` first, fences direct
    off->on activation (`use_scorecard_ranking_inputs: False -> True`), skips snapshot
    emission on no-op saves, and appends one immutable `ranking_snapshots` row inside the
    same transaction on every effective change.
    """
    ctx = _require_explicit_manager(auth_context)
    validated = RankingPolicyConfig(
        enabled=policy.enabled,
        tier1_reliability_threshold=policy.tier1_reliability_threshold,
        tier2_floor_reliability_pct=policy.tier2_floor_reliability_pct,
        tardy_weight=policy.tardy_weight,
        lookback_days=policy.lookback_days,
        min_scheduled_shifts_for_tier2=policy.min_scheduled_shifts_for_tier2,
        legacy_review_acknowledged=policy.legacy_review_acknowledged,
        use_scorecard_ranking_inputs=policy.use_scorecard_ranking_inputs,
        driving_target_minutes=policy.driving_target_minutes,
        min_performance_shifts=policy.min_performance_shifts,
        morning_shift_start_time=policy.morning_shift_start_time,
        afternoon_shift_start_time=policy.afternoon_shift_start_time,
        shift_midpoint_cutoff_time=policy.shift_midpoint_cutoff_time,
        short_shift_display_minutes=policy.short_shift_display_minutes,
        scorecard_drive_weight=policy.scorecard_drive_weight,
        scorecard_on_time_weight=policy.scorecard_on_time_weight,
        scorecard_speed_weight=policy.scorecard_speed_weight,
        scorecard_target_weight=policy.scorecard_target_weight,
        scorecard_incomplete_weight=policy.scorecard_incomplete_weight,
    )
    actor = format_manager_actor(ctx)
    now_utc = datetime.now(UTC)

    await _acquire_d008_system_lock(session)

    stmt = (
        select(RankingPolicyConfigORM)
        .where(RankingPolicyConfigORM.id == 1)
        .with_for_update()
    )
    existing = (await session.execute(stmt)).scalars().first()
    before_policy = (
        _policy_from_orm(existing) if existing is not None else RankingPolicyConfig()
    )
    if (
        not before_policy.use_scorecard_ranking_inputs
        and validated.use_scorecard_ranking_inputs
    ):
        raise ValueError(
            "Cannot enable use_scorecard_ranking_inputs via generic policy update; "
            "use the reviewed activation workflow."
        )

    if existing is not None and before_policy == validated:
        return before_policy

    if existing is not None:
        _apply_policy_to_orm(existing, validated, actor=actor, now_utc=now_utc)
        row = existing
    else:
        row = _build_policy_orm(validated, actor=actor, now_utc=now_utc)
        try:
            async with _insert_savepoint(session):
                session.add(row)
                await session.flush()
        except IntegrityError:
            raced = (await session.execute(stmt)).scalars().first()
            if raced is None:
                raise
            before_policy = _policy_from_orm(raced)
            if (
                not before_policy.use_scorecard_ranking_inputs
                and validated.use_scorecard_ranking_inputs
            ):
                raise ValueError(
                    "Cannot enable use_scorecard_ranking_inputs via generic policy update; "
                    "use the reviewed activation workflow."
                ) from None
            if before_policy == validated:
                return before_policy
            _apply_policy_to_orm(raced, validated, actor=actor, now_utc=now_utc)
            row = raced

    await session.flush()
    saved_policy = _policy_from_orm(row)
    if before_policy != saved_policy:
        from src.ranking_history_store import (
            CAUSE_MODE_DEACTIVATION,
            CAUSE_POLICY_UPDATE,
        )

        snapshot_cause = (
            CAUSE_MODE_DEACTIVATION
            if (
                before_policy.use_scorecard_ranking_inputs
                and not saved_policy.use_scorecard_ranking_inputs
            )
            else CAUSE_POLICY_UPDATE
        )
        await _append_config_snapshot_in_session(
            session,
            cause=snapshot_cause,
            auth_context=ctx,
            drivers=drivers,
            as_of_date=as_of_date,
            event_id=event_id,
        )
    return saved_policy


async def update_ranking_policy(
    policy: RankingPolicyConfig,
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> RankingPolicyConfig:
    """Persists an updated Manager-only ranking policy configuration with atomic snapshot history."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> RankingPolicyConfig:
        return await _execute_update_ranking_policy(
            db,
            policy,
            auth_context=ctx,
            drivers=drivers,
            as_of_date=as_of_date,
            event_id=event_id,
        )

    return await _run_write(_op, session=session, session_factory=session_factory)


async def _execute_acknowledge_legacy_review(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
) -> RankingPolicyConfig:
    """Sets `legacy_review_acknowledged=True` in-place and appends one immutable snapshot if changed."""
    ctx = _require_explicit_manager(auth_context)
    actor = format_manager_actor(ctx)
    now_utc = datetime.now(UTC)

    await _acquire_d008_system_lock(session)

    stmt = (
        select(RankingPolicyConfigORM)
        .where(RankingPolicyConfigORM.id == 1)
        .with_for_update()
    )
    existing = (await session.execute(stmt)).scalars().first()
    if existing is not None:
        if bool(existing.legacy_review_acknowledged):
            return _policy_from_orm(existing)
        existing.legacy_review_acknowledged = True
        existing.updated_by = actor
        existing.updated_at = now_utc
        row = existing
    else:
        row = _build_policy_orm(
            RankingPolicyConfig(legacy_review_acknowledged=True),
            actor=actor,
            now_utc=now_utc,
        )
        try:
            async with _insert_savepoint(session):
                session.add(row)
                await session.flush()
        except IntegrityError:
            raced = (await session.execute(stmt)).scalars().first()
            if raced is None:
                raise
            if bool(raced.legacy_review_acknowledged):
                return _policy_from_orm(raced)
            raced.legacy_review_acknowledged = True
            raced.updated_by = actor
            raced.updated_at = now_utc
            row = raced

    await session.flush()
    saved_policy = _policy_from_orm(row)
    from src.ranking_history_store import CAUSE_LEGACY_REVIEW_ACK

    await _append_config_snapshot_in_session(
        session,
        cause=CAUSE_LEGACY_REVIEW_ACK,
        auth_context=ctx,
        drivers=drivers,
        as_of_date=as_of_date,
        event_id=event_id,
    )
    return saved_policy


async def acknowledge_legacy_review(
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> RankingPolicyConfig:
    """Marks legacy attendance review acknowledged while preserving all stored policy settings."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> RankingPolicyConfig:
        return await _execute_acknowledge_legacy_review(
            db,
            auth_context=ctx,
            drivers=drivers,
            as_of_date=as_of_date,
            event_id=event_id,
        )

    return await _run_write(_op, session=session, session_factory=session_factory)


@dataclass(frozen=True)
class ScorecardModeSwitchResult:
    """Typed result of a reviewed scorecard mode activation or return-to-legacy switch."""

    policy: RankingPolicyConfig
    snapshot: RankingSnapshotDTO | None
    changed: bool
    comparison: ScorecardModeComparisonResult | None = None


async def _execute_activate_scorecard_ranking_inputs(
    session: AsyncSession,
    drivers: Sequence[DriverProfile],
    *,
    reviewed_fingerprint: str,
    auth_context: AuthContext | None,
    as_of_date: date | None = None,
    policy_override: RankingPolicyConfig | None = None,
    event_id: str | None = None,
) -> ScorecardModeSwitchResult:
    """Verifies actor-bound consent under D-008 lock, enables scorecard inputs, and appends history."""
    ctx = require_explicit_manager(auth_context)
    from src.scorecard_comparison import (
        _validate_reviewed_fingerprint,
        verify_activation_comparison_in_session,
    )

    clean_fp = _validate_reviewed_fingerprint(reviewed_fingerprint)
    driver_list = list(drivers)

    await _acquire_d008_system_lock(session)

    stmt = (
        select(RankingPolicyConfigORM)
        .where(RankingPolicyConfigORM.id == 1)
        .with_for_update()
    )
    existing = (await session.execute(stmt)).scalars().first()

    verified = await verify_activation_comparison_in_session(
        session,
        driver_list,
        reviewed_fingerprint=clean_fp,
        auth_context=ctx,
        as_of_date=as_of_date,
        policy_override=policy_override,
    )

    target_policy = verified.proposed_policy
    if existing is not None:
        current_policy = _policy_from_orm(existing)
        if (
            current_policy.use_scorecard_ranking_inputs
            and current_policy == target_policy
        ):
            return ScorecardModeSwitchResult(
                policy=current_policy,
                snapshot=None,
                changed=False,
                comparison=verified,
            )

    actor = format_manager_actor(ctx)
    now_utc = datetime.now(UTC)

    if existing is not None:
        _apply_policy_to_orm(existing, target_policy, actor=actor, now_utc=now_utc)
        row = existing
    else:
        row = _build_policy_orm(target_policy, actor=actor, now_utc=now_utc)
        try:
            async with _insert_savepoint(session):
                session.add(row)
                await session.flush()
        except IntegrityError:
            raced = (await session.execute(stmt)).scalars().first()
            if raced is None:
                raise
            raced_policy = _policy_from_orm(raced)
            if (
                raced_policy.use_scorecard_ranking_inputs
                and raced_policy == target_policy
            ):
                return ScorecardModeSwitchResult(
                    policy=raced_policy,
                    snapshot=None,
                    changed=False,
                    comparison=verified,
                )
            _apply_policy_to_orm(raced, target_policy, actor=actor, now_utc=now_utc)
            row = raced

    await session.flush()
    from src.ranking_history_store import (
        CAUSE_MODE_ACTIVATION,
        append_ranking_snapshot_in_session,
    )

    snapshot = await append_ranking_snapshot_in_session(
        session,
        cause=CAUSE_MODE_ACTIVATION,
        auth_context=ctx,
        drivers=driver_list,
        as_of_date=verified.as_of_date,
        event_id=event_id,
        input_summary_extra={
            "comparison_fingerprint": verified.comparison_fingerprint,
            "comparison_rule_version": verified.rule_version,
            "moved_driver_count": verified.moved_driver_count,
        },
    )
    return ScorecardModeSwitchResult(
        policy=_policy_from_orm(row),
        snapshot=snapshot,
        changed=True,
        comparison=verified,
    )


async def activate_scorecard_ranking_inputs(
    drivers: Sequence[DriverProfile],
    *,
    reviewed_fingerprint: str,
    auth_context: AuthContext | None,
    as_of_date: date | None = None,
    policy_override: RankingPolicyConfig | None = None,
    event_id: str | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> ScorecardModeSwitchResult:
    """Atomically activates `use_scorecard_ranking_inputs=True` after verifying reviewed consent."""
    ctx = require_explicit_manager(auth_context)
    from src.scorecard_comparison import _validate_reviewed_fingerprint

    clean_fp = _validate_reviewed_fingerprint(reviewed_fingerprint)
    driver_list = list(drivers)

    async def _op(db: AsyncSession) -> ScorecardModeSwitchResult:
        return await _execute_activate_scorecard_ranking_inputs(
            db,
            driver_list,
            reviewed_fingerprint=clean_fp,
            auth_context=ctx,
            as_of_date=as_of_date,
            policy_override=policy_override,
            event_id=event_id,
        )

    return await _run_write(_op, session=session, session_factory=session_factory)


async def _execute_deactivate_scorecard_ranking_inputs(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
) -> ScorecardModeSwitchResult:
    """Atomically returns ranking mode to legacy (`False`) under D-008 lock with snapshot history."""
    ctx = require_explicit_manager(auth_context)
    await _acquire_d008_system_lock(session)

    stmt = (
        select(RankingPolicyConfigORM)
        .where(RankingPolicyConfigORM.id == 1)
        .with_for_update()
    )
    existing = (await session.execute(stmt)).scalars().first()
    if existing is None:
        return ScorecardModeSwitchResult(
            policy=RankingPolicyConfig(),
            snapshot=None,
            changed=False,
            comparison=None,
        )
    if not bool(existing.use_scorecard_ranking_inputs):
        return ScorecardModeSwitchResult(
            policy=_policy_from_orm(existing),
            snapshot=None,
            changed=False,
            comparison=None,
        )

    existing.use_scorecard_ranking_inputs = False
    existing.updated_by = format_manager_actor(ctx)
    existing.updated_at = datetime.now(UTC)
    await session.flush()

    from src.ranking_history_store import (
        CAUSE_MODE_DEACTIVATION,
        append_ranking_snapshot_in_session,
    )

    snapshot = await append_ranking_snapshot_in_session(
        session,
        cause=CAUSE_MODE_DEACTIVATION,
        auth_context=ctx,
        drivers=drivers,
        as_of_date=as_of_date,
        event_id=event_id,
    )
    return ScorecardModeSwitchResult(
        policy=_policy_from_orm(existing),
        snapshot=snapshot,
        changed=True,
        comparison=None,
    )


async def deactivate_scorecard_ranking_inputs(
    *,
    auth_context: AuthContext | None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> ScorecardModeSwitchResult:
    """Explicitly returns ranking mode to legacy (`use_scorecard_ranking_inputs=False`) atomically."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> ScorecardModeSwitchResult:
        return await _execute_deactivate_scorecard_ranking_inputs(
            db,
            auth_context=ctx,
            drivers=drivers,
            as_of_date=as_of_date,
            event_id=event_id,
        )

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


def needs_default_ranking_metrics_seed(
    metrics: Sequence[RankingMetricSpec],
) -> bool:
    """Returns True iff stored metrics are empty or untouched legacy 50/25/25 defaults."""
    return not metrics or _is_untouched_legacy_default_metrics(
        {m.metric_key: m for m in metrics}
    )


def _resolve_read_only_metrics(
    metrics: list[RankingMetricSpec],
) -> list[RankingMetricSpec]:
    """Substitutes default 50/30/20 metrics in memory for unseeded or untouched legacy 50/25/25 DBs."""
    if needs_default_ranking_metrics_seed(metrics):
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
                    async with _insert_savepoint(session):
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
                async with _insert_savepoint(session):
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


def _validate_metric_spec(spec: RankingMetricSpec) -> RankingMetricSpec:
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
    return validated


async def _apply_upsert_ranking_metric_in_session(
    session: AsyncSession,
    spec: RankingMetricSpec,
    *,
    auth_context: AuthContext,
) -> tuple[RankingMetricSpec, bool]:
    """Upserts one ranking metric inside an already-locked transaction; returns `(spec, changed)`."""
    _require_explicit_manager(auth_context)
    validated = _validate_metric_spec(spec)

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
    target = RankingMetricSpec(
        metric_key=validated.metric_key,
        display_name=validated.display_name,
        weight=validated.weight,
        direction=validated.direction,
        normalization_mode=validated.normalization_mode,
        is_builtin=effective_is_builtin,
        is_active=validated.is_active,
        display_order=validated.display_order,
    )

    if existing is not None:
        before = _metric_from_orm(existing)
        if before == target:
            return (before, False)
        existing.display_name = target.display_name
        existing.is_builtin = target.is_builtin
        existing.is_active = target.is_active
        existing.weight = target.weight
        existing.direction = target.direction
        existing.normalization_mode = target.normalization_mode
        existing.display_order = target.display_order
        existing.updated_at = now_utc
        row = existing
    else:
        row = RankingMetricDefinitionORM(
            metric_key=target.metric_key,
            display_name=target.display_name,
            is_builtin=target.is_builtin,
            is_active=target.is_active,
            weight=target.weight,
            direction=target.direction,
            normalization_mode=target.normalization_mode,
            display_order=target.display_order,
            created_at=now_utc,
            updated_at=now_utc,
        )
        session.add(row)

    await session.flush()
    return (_metric_from_orm(row), True)


async def _execute_upsert_ranking_metric(
    session: AsyncSession,
    spec: RankingMetricSpec,
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
) -> RankingMetricSpec:
    """Creates or updates a ranking metric definition with D-008 locking and immutable history."""
    ctx = _require_explicit_manager(auth_context)
    validated = _validate_metric_spec(spec)
    await _acquire_d008_system_lock(session)
    saved, changed = await _apply_upsert_ranking_metric_in_session(
        session, validated, auth_context=ctx
    )
    if changed:
        from src.ranking_history_store import CAUSE_METRIC_CHANGE

        await _append_config_snapshot_in_session(
            session,
            cause=CAUSE_METRIC_CHANGE,
            auth_context=ctx,
            drivers=drivers,
            as_of_date=as_of_date,
            event_id=event_id,
        )
    return saved


async def upsert_ranking_metric(
    spec: RankingMetricSpec,
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> RankingMetricSpec:
    """Creates or updates a built-in or custom ranking metric definition."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> RankingMetricSpec:
        return await _execute_upsert_ranking_metric(
            db,
            spec,
            auth_context=ctx,
            drivers=drivers,
            as_of_date=as_of_date,
            event_id=event_id,
        )

    return await _run_write(_op, session=session, session_factory=session_factory)


async def bulk_upsert_ranking_metrics(
    specs: Sequence[RankingMetricSpec],
    *,
    auth_context: AuthContext | None = None,
    seed_defaults_if_needed: bool = False,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> list[RankingMetricSpec]:
    """Atomically upserts multiple ranking metric definitions with at most one snapshot."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> list[RankingMetricSpec]:
        if not specs and not seed_defaults_if_needed:
            return []
        validated_specs = [_validate_metric_spec(spec) for spec in specs]
        await _acquire_d008_system_lock(db)
        before_raw = await _execute_list_ranking_metrics(
            db, auth_context=ctx, seed_defaults=False
        )
        before_effective = {
            m.metric_key: m for m in _resolve_read_only_metrics(before_raw)
        }
        if seed_defaults_if_needed and needs_default_ranking_metrics_seed(before_raw):
            await _execute_seed_default_ranking_metrics(db, auth_context=ctx)
        saved: list[RankingMetricSpec] = []
        for spec in validated_specs:
            saved_spec, _ = await _apply_upsert_ranking_metric_in_session(
                db, spec, auth_context=ctx
            )
            saved.append(saved_spec)
        after_raw = await _execute_list_ranking_metrics(
            db, auth_context=ctx, seed_defaults=False
        )
        after_effective = {
            m.metric_key: m for m in _resolve_read_only_metrics(after_raw)
        }
        if before_effective != after_effective:
            from src.ranking_history_store import CAUSE_METRIC_CHANGE

            await _append_config_snapshot_in_session(
                db,
                cause=CAUSE_METRIC_CHANGE,
                auth_context=ctx,
                drivers=drivers,
                as_of_date=as_of_date,
                event_id=event_id,
            )
        return saved

    return await _run_write(_op, session=session, session_factory=session_factory)


async def _execute_delete_ranking_metric(
    session: AsyncSession,
    metric_key: str,
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
) -> bool:
    """Deletes a custom metric definition (cascading `driver_ranking_values`); rejects built-ins."""
    ctx = _require_explicit_manager(auth_context)
    clean_key = _validate_metric_key(metric_key)
    if clean_key in BUILTIN_METRIC_KEYS:
        raise ValueError(f"Built-in ranking metric {clean_key!r} cannot be deleted.")

    await _acquire_d008_system_lock(session)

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
    from src.ranking_history_store import CAUSE_METRIC_CHANGE

    await _append_config_snapshot_in_session(
        session,
        cause=CAUSE_METRIC_CHANGE,
        auth_context=ctx,
        drivers=drivers,
        as_of_date=as_of_date,
        event_id=event_id,
    )
    return True


async def delete_ranking_metric(
    metric_key: str,
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> bool:
    """Deletes a custom ranking metric (cascading its stored driver values); rejects built-ins."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> bool:
        return await _execute_delete_ranking_metric(
            db,
            metric_key,
            auth_context=ctx,
            drivers=drivers,
            as_of_date=as_of_date,
            event_id=event_id,
        )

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


async def _apply_upsert_driver_ranking_value_in_session(
    session: AsyncSession,
    driver_name: str,
    metric_key: str,
    numeric_value: float,
    *,
    auth_context: AuthContext,
) -> tuple[float, bool]:
    """Upserts one custom driver metric value inside an already-locked tx; returns `(val, changed)`."""
    ctx = _require_explicit_manager(auth_context)
    clean_drv = _validate_driver_name(driver_name)
    clean_key = _validate_metric_key(metric_key)
    clean_val = _validate_finite_numeric(numeric_value, f"{clean_key}[{clean_drv}]")

    metric_row = await session.get(RankingMetricDefinitionORM, clean_key)
    if metric_row is None:
        raise ValueError(f"Unknown ranking metric_key: {clean_key!r}")

    actor = format_manager_actor(ctx)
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
        if float(existing.numeric_value) == clean_val:
            return (clean_val, False)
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
    return (clean_val, True)


async def _execute_upsert_driver_ranking_value(
    session: AsyncSession,
    driver_name: str,
    metric_key: str,
    numeric_value: float,
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
) -> float:
    """Upserts one custom driver metric value with D-008 locking and immutable history."""
    ctx = _require_explicit_manager(auth_context)
    clean_drv = _validate_driver_name(driver_name)
    clean_key = _validate_metric_key(metric_key)
    clean_val = _validate_finite_numeric(numeric_value, f"{clean_key}[{clean_drv}]")
    await _acquire_d008_system_lock(session)
    val, changed = await _apply_upsert_driver_ranking_value_in_session(
        session, clean_drv, clean_key, clean_val, auth_context=ctx
    )
    if changed:
        from src.ranking_history_store import CAUSE_VALUE_CHANGE

        await _append_config_snapshot_in_session(
            session,
            cause=CAUSE_VALUE_CHANGE,
            auth_context=ctx,
            drivers=drivers,
            as_of_date=as_of_date,
            event_id=event_id,
        )
    return val


async def upsert_driver_ranking_value(
    driver_name: str,
    metric_key: str,
    numeric_value: float,
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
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
            drivers=drivers,
            as_of_date=as_of_date,
            event_id=event_id,
        )

    return await _run_write(_op, session=session, session_factory=session_factory)


async def _apply_bulk_upsert_driver_ranking_values_in_session(
    session: AsyncSession,
    values: Mapping[tuple[str, str], float],
    *,
    auth_context: AuthContext,
) -> tuple[dict[tuple[str, str], float], bool]:
    """Validates and bulk-upserts values inside an already-locked tx; returns `(persisted, changed)`."""
    ctx = _require_explicit_manager(auth_context)
    if not values:
        return ({}, False)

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

    actor = format_manager_actor(ctx)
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
    any_changed = False
    for (drv_lower, clean_key), (clean_drv, _, clean_val) in deduped.items():
        existing = existing_by_lower.get((drv_lower, clean_key))
        if existing is not None:
            if float(existing.numeric_value) != clean_val:
                existing.numeric_value = clean_val
                existing.updated_by = actor
                existing.updated_at = now_utc
                any_changed = True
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
            any_changed = True

    if any_changed:
        await session.flush()
    return (persisted, any_changed)


async def _execute_bulk_upsert_driver_ranking_values(
    session: AsyncSession,
    values: Mapping[tuple[str, str], float],
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
) -> dict[tuple[str, str], float]:
    """Atomically validates and bulk-upserts values with D-008 locking and one snapshot."""
    ctx = _require_explicit_manager(auth_context)
    if not values:
        return {}
    await _acquire_d008_system_lock(session)
    persisted, changed = await _apply_bulk_upsert_driver_ranking_values_in_session(
        session, values, auth_context=ctx
    )
    if changed:
        from src.ranking_history_store import CAUSE_VALUE_CHANGE

        await _append_config_snapshot_in_session(
            session,
            cause=CAUSE_VALUE_CHANGE,
            auth_context=ctx,
            drivers=drivers,
            as_of_date=as_of_date,
            event_id=event_id,
        )
    return persisted


async def bulk_upsert_driver_ranking_values(
    values: Mapping[tuple[str, str], float],
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> dict[tuple[str, str], float]:
    """Bulk-upserts validated driver custom ranking values in a single atomic transaction."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> dict[tuple[str, str], float]:
        return await _execute_bulk_upsert_driver_ranking_values(
            db,
            values,
            auth_context=ctx,
            drivers=drivers,
            as_of_date=as_of_date,
            event_id=event_id,
        )

    return await _run_write(_op, session=session, session_factory=session_factory)


async def _apply_delete_driver_ranking_value_in_session(
    session: AsyncSession,
    driver_name: str,
    metric_key: str,
    *,
    auth_context: AuthContext,
) -> bool:
    """Deletes one custom driver metric value inside an already-locked transaction."""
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


async def _execute_delete_driver_ranking_value(
    session: AsyncSession,
    driver_name: str,
    metric_key: str,
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
) -> bool:
    """Deletes a single driver's custom metric value with D-008 locking and immutable history."""
    ctx = _require_explicit_manager(auth_context)
    clean_drv = _validate_driver_name(driver_name)
    clean_key = _validate_metric_key(metric_key)
    await _acquire_d008_system_lock(session)
    deleted = await _apply_delete_driver_ranking_value_in_session(
        session, clean_drv, clean_key, auth_context=ctx
    )
    if deleted:
        from src.ranking_history_store import CAUSE_VALUE_CHANGE

        await _append_config_snapshot_in_session(
            session,
            cause=CAUSE_VALUE_CHANGE,
            auth_context=ctx,
            drivers=drivers,
            as_of_date=as_of_date,
            event_id=event_id,
        )
    return deleted


async def delete_driver_ranking_value(
    driver_name: str,
    metric_key: str,
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> bool:
    """Deletes a single driver's stored custom metric value if present."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> bool:
        return await _execute_delete_driver_ranking_value(
            db,
            driver_name,
            metric_key,
            auth_context=ctx,
            drivers=drivers,
            as_of_date=as_of_date,
            event_id=event_id,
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
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
) -> DriverRankOverride:
    """Case-insensitively upserts a manual rank pin with D-008 locking and immutable history."""
    ctx = _require_explicit_manager(auth_context)
    if isinstance(manual_rank, bool):
        raise TypeError(f"manual_rank must be an integer >= 1, got {manual_rank!r}")
    clean_drv = _validate_driver_name(driver_name)
    actor = format_manager_actor(ctx)
    validated = DriverRankOverride(
        driver_name=clean_drv,
        manual_rank=manual_rank,
        override_reason=override_reason,
        updated_by=actor,
    )
    now_utc = datetime.now(UTC)

    await _acquire_d008_system_lock(session)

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
        if (
            int(existing.manual_rank) == validated.manual_rank
            and existing.override_reason == validated.override_reason
        ):
            return _override_from_orm(existing)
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
            async with _insert_savepoint(session):
                session.add(row)
                await session.flush()
        except IntegrityError:
            # Concurrent case-variant insert hit uq_driver_rank_overrides_lower_name
            raced = (await session.execute(stmt)).scalars().first()
            if raced is None:
                raise
            if (
                int(raced.manual_rank) == validated.manual_rank
                and raced.override_reason == validated.override_reason
            ):
                return _override_from_orm(raced)
            raced.manual_rank = validated.manual_rank
            raced.override_reason = validated.override_reason
            raced.updated_by = actor
            raced.updated_at = now_utc
            row = raced

    await session.flush()
    saved = _override_from_orm(row)
    from src.ranking_history_store import CAUSE_OVERRIDE_CHANGE

    await _append_config_snapshot_in_session(
        session,
        cause=CAUSE_OVERRIDE_CHANGE,
        auth_context=ctx,
        drivers=drivers,
        as_of_date=as_of_date,
        event_id=event_id,
    )
    return saved


async def upsert_driver_rank_override(
    driver_name: str,
    manual_rank: int,
    override_reason: str,
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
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
            drivers=drivers,
            as_of_date=as_of_date,
            event_id=event_id,
        )

    return await _run_write(_op, session=session, session_factory=session_factory)


async def _execute_delete_driver_rank_override(
    session: AsyncSession,
    driver_name: str,
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
) -> bool:
    """Case-insensitively deletes a driver's manual rank override with D-008 locking and history."""
    ctx = _require_explicit_manager(auth_context)
    clean_drv = _validate_driver_name(driver_name)

    await _acquire_d008_system_lock(session)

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
    from src.ranking_history_store import CAUSE_OVERRIDE_CHANGE

    await _append_config_snapshot_in_session(
        session,
        cause=CAUSE_OVERRIDE_CHANGE,
        auth_context=ctx,
        drivers=drivers,
        as_of_date=as_of_date,
        event_id=event_id,
    )
    return True


async def delete_driver_rank_override(
    driver_name: str,
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> bool:
    """Deletes a driver's manual rank override case-insensitively."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> bool:
        return await _execute_delete_driver_rank_override(
            db,
            driver_name,
            auth_context=ctx,
            drivers=drivers,
            as_of_date=as_of_date,
            event_id=event_id,
        )

    return await _run_write(_op, session=session, session_factory=session_factory)


# ==============================================================================
# 7. `_bg_loop`-SAFE LIVE DB ATTENDANCE AGGREGATION & SNAPSHOT EVALUATION
# ==============================================================================


async def _load_db_attendance_summaries(
    session: AsyncSession,
    *,
    lookback_days: int = 60,
    as_of_date: date | None = None,
    auth_context: AuthContext | None = None,
) -> dict[str, DriverAttendanceSummary]:
    """
    Aggregates per-driver attendance counts directly from DB tables (`D-013d`).

    Evaluates completed/current shifts strictly within `[end_dt - (lookback_days - 1), end_dt]`
    where `end_dt = as_of_date or get_hub_today()` (`include_future_cycle_days=False`).
    Enforces fail-closed explicit manager authorization BEFORE any SQL query.
    Zero `st.session_state` access and zero nested `run_async()` calls.
    """
    ctx = _require_explicit_manager(auth_context)
    end_dt = as_of_date if as_of_date is not None else get_hub_today()
    start_dt = end_dt - timedelta(days=max(1, int(lookback_days)) - 1)

    # 1-4. Canonical schedule slots + authoritative call-out & tardiness ledgers
    ledger = await load_schedule_and_attendance_in_session(
        session,
        start_date=start_dt,
        end_date=end_dt,
        auth_context=ctx,
    )

    # 5. Aggregate per driver
    display_by_lower: dict[str, str] = {}
    sched_counts: dict[str, int] = {}
    unexcused_co_counts: dict[str, int] = {}
    excused_co_counts: dict[str, int] = {}
    unexcused_td_counts: dict[str, int] = {}
    excused_td_counts: dict[str, int] = {}

    for (_cal_iso, drv_lower, _shf), drv_display in ledger.scheduled_slots.items():
        display_by_lower.setdefault(drv_lower, drv_display)
        sched_counts[drv_lower] = sched_counts.get(drv_lower, 0) + 1

    for (_cal_iso, drv_lower, _shf), co_ev in ledger.callout_events_by_slot.items():
        if co_ev.is_excused:
            excused_co_counts[drv_lower] = excused_co_counts.get(drv_lower, 0) + 1
        else:
            unexcused_co_counts[drv_lower] = unexcused_co_counts.get(drv_lower, 0) + 1

    for (_cal_iso, drv_lower, _shf), td_ev in ledger.tardiness_events_by_slot.items():
        if td_ev.is_excused:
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
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> dict[str, DriverAttendanceSummary]:
        return await _load_db_attendance_summaries(
            db,
            lookback_days=lookback_days,
            as_of_date=as_of_date,
            auth_context=ctx,
        )

    return await _run_read(_op, session=session, session_factory=session_factory)


@dataclass(frozen=True)
class ScorecardDataStateSnapshot:
    """Read-only scalar row-version snapshot of scorecard tables in `window` for consent binding."""

    shift_rows: tuple[tuple[object, ...], ...] = ()
    exception_rows: tuple[tuple[object, ...], ...] = ()
    driver_summary_rows: tuple[tuple[object, ...], ...] = ()


@dataclass(frozen=True)
class RankingEvaluationInputs:
    """Single-session inputs loaded for evaluating legacy and/or scorecard rankings."""

    as_of_date: date
    window: DateWindow
    policy: RankingPolicyConfig
    metrics: list[RankingMetricSpec]
    custom_values: dict[tuple[str, str], float]
    overrides: list[DriverRankOverride]
    attendance_by_driver: dict[str, DriverAttendanceSummary]
    scorecard_inputs: dict[str, ScorecardMetricInputsDTO] | None = None
    scorecard_data_state: ScorecardDataStateSnapshot | None = None


async def _load_scorecard_data_state_in_session(
    db: AsyncSession,
    *,
    window: DateWindow,
) -> ScorecardDataStateSnapshot:
    """Loads O(1)-query scalar row/version state for shifts, exceptions, and CSV 1 summaries.

    Strictly read-only (`SELECT` only), zero per-driver fan-out, and excludes all free-text
    notes/reasons/addresses so consent fingerprints bind exact row versions without PII.
    """
    shift_result = (
        await db.execute(
            select(
                SamsaraShiftRecordORM.id,
                SamsaraShiftRecordORM.canonical_driver_key,
                SamsaraShiftRecordORM.shift_date,
                SamsaraShiftRecordORM.natural_shift_key,
                SamsaraShiftRecordORM.driving_seconds,
                SamsaraShiftRecordORM.break_seconds,
                SamsaraShiftRecordORM.speeding_seconds,
                SamsaraShiftRecordORM.on_duty_seconds,
                SamsaraShiftRecordORM.speed_tracked_seconds,
                SamsaraShiftRecordORM.duty_record_incomplete,
                SamsaraShiftRecordORM.source_import_batch_id,
                SamsaraShiftRecordORM.last_updated_batch_id,
                SamsaraShiftRecordORM.version,
            )
            .where(
                SamsaraShiftRecordORM.shift_date >= window.start_date,
                SamsaraShiftRecordORM.shift_date <= window.end_date,
            )
            .order_by(SamsaraShiftRecordORM.id.asc())
        )
    ).all()
    shift_rows = tuple(
        (
            int(r[0]),
            str(r[1]),
            r[2].isoformat(),
            str(r[3]),
            int(r[4]),
            int(r[5]),
            int(r[6]),
            int(r[7]) if r[7] is not None else None,
            int(r[8]) if r[8] is not None else None,
            bool(r[9]),
            int(r[10]),
            int(r[11]),
            int(r[12]),
        )
        for r in shift_result
    )

    exc_result = (
        await db.execute(
            select(
                PerformanceExceptionORM.id,
                PerformanceExceptionORM.canonical_driver_key,
                PerformanceExceptionORM.shift_date,
                PerformanceExceptionORM.samsara_shift_record_id,
                PerformanceExceptionORM.logical_shift_key,
                PerformanceExceptionORM.category,
                PerformanceExceptionORM.is_excused,
                PerformanceExceptionORM.exclude_from_attendance,
                PerformanceExceptionORM.exclude_from_punctuality,
                PerformanceExceptionORM.exclude_from_drive_time,
                PerformanceExceptionORM.exclude_from_target_rate,
                PerformanceExceptionORM.exclude_from_incomplete_rate,
                PerformanceExceptionORM.is_active,
                PerformanceExceptionORM.version,
            )
            .where(
                PerformanceExceptionORM.shift_date >= window.start_date,
                PerformanceExceptionORM.shift_date <= window.end_date,
            )
            .order_by(PerformanceExceptionORM.id.asc())
        )
    ).all()
    exception_rows = tuple(
        (
            int(r[0]),
            str(r[1]),
            r[2].isoformat(),
            int(r[3]) if r[3] is not None else None,
            str(r[4]) if r[4] is not None else None,
            str(r[5]),
            bool(r[6]),
            bool(r[7]),
            bool(r[8]),
            bool(r[9]),
            bool(r[10]),
            bool(r[11]),
            bool(r[12]),
            int(r[13]),
        )
        for r in exc_result
    )

    summary_result = (
        await db.execute(
            select(
                SamsaraDriverSummaryORM.id,
                SamsaraDriverSummaryORM.batch_id,
                SamsaraImportBatchORM.version,
                SamsaraDriverSummaryORM.source_identity_key,
                SamsaraDriverSummaryORM.resolved_driver_key,
                SamsaraDriverSummaryORM.total_shifts_worked,
                SamsaraDriverSummaryORM.total_drive_seconds,
                SamsaraDriverSummaryORM.pooled_speeding_pct,
                SamsaraDriverSummaryORM.speeding_pct_precision,
                SamsaraDriverSummaryORM.validation_result,
                SamsaraDriverSummaryORM.covered_row_fingerprint,
            )
            .join(
                SamsaraImportBatchORM,
                SamsaraDriverSummaryORM.batch_id == SamsaraImportBatchORM.id,
            )
            .where(
                SamsaraImportBatchORM.status == "committed",
                SamsaraDriverSummaryORM.window_start_date == window.start_date,
                SamsaraDriverSummaryORM.window_end_date == window.end_date,
            )
            .order_by(SamsaraDriverSummaryORM.id.asc())
        )
    ).all()
    quant = Decimal("0.0001")
    driver_summary_rows = tuple(
        (
            int(r[0]),
            int(r[1]),
            int(r[2]),
            str(r[3]),
            str(r[4]) if r[4] is not None else None,
            int(r[5]),
            int(r[6]),
            str(Decimal(str(r[7])).quantize(quant)) if r[7] is not None else None,
            int(r[8]),
            str(r[9]),
            str(r[10]) if r[10] is not None else None,
        )
        for r in summary_result
    )

    return ScorecardDataStateSnapshot(
        shift_rows=shift_rows,
        exception_rows=exception_rows,
        driver_summary_rows=driver_summary_rows,
    )


async def load_ranking_inputs_in_session(
    db: AsyncSession,
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext | None,
    as_of_date: date | None = None,
    seed_defaults: bool = False,
    attendance_by_driver: Mapping[str, DriverAttendanceSummary] | None = None,
    policy_override: RankingPolicyConfig | None = None,
    include_scorecard_inputs: bool | None = None,
    include_scorecard_state: bool = False,
) -> RankingEvaluationInputs:
    """Loads all persisted ranking inputs over ONE DB session and single cutoff date.

    - Enforces explicit Dispatch Manager authorization BEFORE any SQL.
    - Resolves `effective_as_of` once so Stage 1 attendance and Stage 2 scorecard
      inputs share the exact same cutoff window.
    - Queries Samsara scorecard tables ONLY when `include_scorecard_inputs` is True
      (or when `include_scorecard_inputs is None` and `policy.use_scorecard_ranking_inputs`
      is True).
    - Optionally loads O(1) scalar row-version state (`scorecard_data_state`) when
      `include_scorecard_state=True` for consent fingerprint binding.
    """
    ctx = _require_explicit_manager(auth_context)
    if as_of_date is not None and (
        not isinstance(as_of_date, date) or isinstance(as_of_date, datetime)
    ):
        raise TypeError(
            f"as_of_date must be datetime.date or None, got {type(as_of_date).__name__}"
        )
    if policy_override is not None and not isinstance(
        policy_override, RankingPolicyConfig
    ):
        raise TypeError(
            "policy_override must be RankingPolicyConfig or None, "
            f"got {type(policy_override).__name__}"
        )

    driver_list = list(drivers)
    effective_as_of = as_of_date if as_of_date is not None else get_hub_today()

    policy = (
        policy_override
        if policy_override is not None
        else await _execute_get_ranking_policy(
            db, auth_context=ctx, seed_if_missing=seed_defaults
        )
    )
    window = DateWindow(
        start_date=effective_as_of
        - timedelta(days=max(1, int(policy.lookback_days)) - 1),
        end_date=effective_as_of,
    )
    metrics = _resolve_read_only_metrics(
        await _execute_list_ranking_metrics(
            db, auth_context=ctx, seed_defaults=seed_defaults
        )
    )
    custom_values = await _execute_list_driver_ranking_values(db, auth_context=ctx)
    overrides = await _execute_list_driver_rank_overrides(db, auth_context=ctx)
    attendance: dict[str, DriverAttendanceSummary] = (
        dict(attendance_by_driver)
        if attendance_by_driver is not None
        else await _load_db_attendance_summaries(
            db,
            lookback_days=policy.lookback_days,
            as_of_date=effective_as_of,
            auth_context=ctx,
        )
    )
    should_load_scorecard = (
        policy.use_scorecard_ranking_inputs
        if include_scorecard_inputs is None
        else bool(include_scorecard_inputs)
    )
    scorecard_inputs: dict[str, ScorecardMetricInputsDTO] | None = None
    if should_load_scorecard:
        _, scorecard_inputs = await load_scorecard_ranking_inputs_in_session(
            db,
            drivers=driver_list,
            auth_context=ctx,
            as_of_date=effective_as_of,
            lookback_days=policy.lookback_days,
            policy_override=policy.to_performance_policy(),
            tardy_weight_override=policy.tardy_weight,
        )
    scorecard_data_state: ScorecardDataStateSnapshot | None = None
    if include_scorecard_state:
        scorecard_data_state = await _load_scorecard_data_state_in_session(
            db, window=window
        )
    return RankingEvaluationInputs(
        as_of_date=effective_as_of,
        window=window,
        policy=policy,
        metrics=metrics,
        custom_values=custom_values,
        overrides=overrides,
        attendance_by_driver=attendance,
        scorecard_inputs=scorecard_inputs,
        scorecard_data_state=scorecard_data_state,
    )


async def _load_and_evaluate_rankings_in_session(
    db: AsyncSession,
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext,
    as_of_date: date | None = None,
    seed_defaults: bool = False,
    attendance_by_driver: Mapping[str, DriverAttendanceSummary] | None = None,
    policy_override: RankingPolicyConfig | None = None,
) -> tuple[
    RankingPolicyConfig,
    list[RankingMetricSpec],
    dict[tuple[str, str], float],
    list[DriverRankOverride],
    dict[str, DriverAttendanceSummary],
    dict[str, DriverRankingSnapshot],
]:
    """Loads persisted ranking inputs and evaluates snapshots in one DB session.

    Resolves `effective_as_of` once per session so Stage 1 attendance and Stage 2
    scorecard inputs share the exact same cutoff date. Queries Samsara scorecard
    tables via `load_scorecard_ranking_inputs_in_session` ONLY when
    `policy.use_scorecard_ranking_inputs` is True.
    """
    driver_list = list(drivers)
    inputs = await load_ranking_inputs_in_session(
        db,
        driver_list,
        auth_context=auth_context,
        as_of_date=as_of_date,
        seed_defaults=seed_defaults,
        attendance_by_driver=attendance_by_driver,
        policy_override=policy_override,
        include_scorecard_inputs=None,
    )
    snapshots = evaluate_driver_rankings(
        driver_list,
        policy=inputs.policy,
        metrics=inputs.metrics,
        attendance_by_driver=inputs.attendance_by_driver,
        custom_values=inputs.custom_values,
        overrides=inputs.overrides,
        scorecard_inputs=inputs.scorecard_inputs,
    )
    return (
        inputs.policy,
        inputs.metrics,
        inputs.custom_values,
        inputs.overrides,
        inputs.attendance_by_driver,
        snapshots,
    )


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
    - Routes through the same unified same-session evaluation path as
      `load_rankings_bundle_db` so live solves and rankings views evaluate identical inputs.
    """
    ctx = _require_explicit_manager(auth_context)
    driver_list = list(drivers)
    if not driver_list:
        return {}

    async def _op(db: AsyncSession) -> dict[str, DriverRankingSnapshot]:
        _, _, _, _, _, snapshots = await _load_and_evaluate_rankings_in_session(
            db,
            driver_list,
            auth_context=ctx,
            as_of_date=as_of_date,
            seed_defaults=False,
            attendance_by_driver=attendance_by_driver,
            policy_override=policy_override,
        )
        return snapshots

    return await _run_read(_op, session=session, session_factory=session_factory)


async def apply_driver_ranking_value_changes(
    upserts: Mapping[tuple[str, str], float],
    deletes: Sequence[tuple[str, str]],
    *,
    auth_context: AuthContext | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> dict[tuple[str, str], float]:
    """Atomically applies custom ranking value upserts and deletes with at most one snapshot."""
    ctx = _require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> dict[tuple[str, str], float]:
        if not upserts and not deletes:
            return {}
        await _acquire_d008_system_lock(db)
        persisted, upserts_changed = (
            await _apply_bulk_upsert_driver_ranking_values_in_session(
                db, upserts, auth_context=ctx
            )
            if upserts
            else ({}, False)
        )
        deletes_changed = False
        for drv_name, metric_key in deletes:
            deleted = await _apply_delete_driver_ranking_value_in_session(
                db, drv_name, metric_key, auth_context=ctx
            )
            deletes_changed = deletes_changed or deleted
        if upserts_changed or deletes_changed:
            from src.ranking_history_store import CAUSE_VALUE_CHANGE

            await _append_config_snapshot_in_session(
                db,
                cause=CAUSE_VALUE_CHANGE,
                auth_context=ctx,
                drivers=drivers,
                as_of_date=as_of_date,
                event_id=event_id,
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
        return await _load_and_evaluate_rankings_in_session(
            db,
            driver_list,
            auth_context=ctx,
            as_of_date=as_of_date,
            seed_defaults=seed_defaults,
        )

    if seed_defaults:
        return await _run_write(_op, session=session, session_factory=session_factory)
    return await _run_read(_op, session=session, session_factory=session_factory)
