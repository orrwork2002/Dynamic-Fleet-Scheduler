"""Append-only Manager-only persistence and reads for immutable `ranking_snapshots` (`D-014c/i`).

Single canonical owner of immutable ranking snapshot writes and reads across policy edits,
metric/value/override changes, reviewed mode switches, and Samsara import commits/reversals.

Zero `streamlit` imports and zero `run_async()` calls — safe inside background loops and
caller-owned SQLAlchemy 2.0 async transactions. Every read and write enforces fail-closed
Dispatch Manager authorization via explicit `auth_context` BEFORE any SQL executes.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.attendance_time import coerce_db_utc_datetime
from src.auth import AuthContext, format_manager_actor, require_explicit_manager
from src.database import DriverProfileORM, RankingSnapshotORM
from src.models import DriverProfile
from src.performance_models import (
    DateWindow,
    RankingDriverSnapshotEntryDTO,
    RankingSnapshotDTO,
)
from src.ranking_engine import (
    DriverRankingSnapshot,
    MetricContribution,
    RankingMetricSpec,
    RankingPolicyConfig,
    evaluate_driver_rankings,
)
from src.ranking_store import (
    SessionFactory,
    load_ranking_inputs_in_session,
    run_read_session,
    serialize_ranking_policy,
    shift_sort_key,
)

logger = logging.getLogger(__name__)

CAUSE_POLICY_UPDATE: str = "policy_update"
CAUSE_LEGACY_REVIEW_ACK: str = "legacy_review_ack"
CAUSE_METRIC_CHANGE: str = "metric_change"
CAUSE_VALUE_CHANGE: str = "value_change"
CAUSE_OVERRIDE_CHANGE: str = "override_change"
CAUSE_MODE_ACTIVATION: str = "mode_activation"
CAUSE_MODE_DEACTIVATION: str = "mode_deactivation"
CAUSE_SAMSARA_IMPORT: str = "samsara_import"
CAUSE_SAMSARA_REVERSAL: str = "samsara_reversal"

VALID_SNAPSHOT_CAUSES: frozenset[str] = frozenset(
    {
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
)

VALID_RANKING_MODES: frozenset[str] = frozenset({"legacy", "scorecard"})
MAX_EVENT_ID_LEN: int = 128
MAX_LIST_LIMIT: int = 500
_WEIGHT_QUANT: Decimal = Decimal("0.0001")

_FORBIDDEN_PRIVATE_KEYS: frozenset[str] = frozenset(
    {
        "manager_notes",
        "manager_note",
        "notes",
        "note",
        "reason",
        "override_reason",
        "exception_reason",
        "exception_notes",
        "callout_reason",
        "tardy_reason",
        "custom_notes",
        "data_notes",
        "data_notes_sanitized",
        "address",
        "street_address",
        "home_address",
        "email",
        "driver_email",
        "phone",
        "phone_number",
        "pin",
        "passcode",
        "password",
        "secret",
        "token",
    }
)

_CORE_INPUT_SUMMARY_KEYS: frozenset[str] = frozenset(
    {
        "as_of_date",
        "window_start_date",
        "window_end_date",
        "ranking_mode",
        "active_driver_count",
        "tier1_driver_count",
        "tier2_driver_count",
        "grace_period_driver_count",
        "insufficient_data_driver_count",
        "manual_override_count",
        "active_metric_count",
        "custom_value_count",
        "attendance_driver_count",
        "scorecard_driver_count",
    }
)

__all__ = [
    "CAUSE_LEGACY_REVIEW_ACK",
    "CAUSE_METRIC_CHANGE",
    "CAUSE_MODE_ACTIVATION",
    "CAUSE_MODE_DEACTIVATION",
    "CAUSE_OVERRIDE_CHANGE",
    "CAUSE_POLICY_UPDATE",
    "CAUSE_SAMSARA_IMPORT",
    "CAUSE_SAMSARA_REVERSAL",
    "CAUSE_VALUE_CHANGE",
    "MAX_EVENT_ID_LEN",
    "MAX_LIST_LIMIT",
    "VALID_RANKING_MODES",
    "VALID_SNAPSHOT_CAUSES",
    "RankingSnapshotConflictError",
    "append_ranking_snapshot_in_session",
    "get_ranking_snapshot",
    "get_ranking_snapshot_in_session",
    "list_ranking_snapshots",
    "list_ranking_snapshots_in_session",
]


class RankingSnapshotConflictError(ValueError):
    """Raised when attempting to insert a ranking snapshot with an existing `event_id`."""


def _validate_cause(cause: str) -> str:
    if not isinstance(cause, str):
        raise TypeError(f"cause must be str, got {type(cause).__name__}.")
    cleaned = cause.strip()
    if cleaned not in VALID_SNAPSHOT_CAUSES:
        raise ValueError(
            f"cause must be one of {sorted(VALID_SNAPSHOT_CAUSES)}, got {cause!r}."
        )
    return cleaned


def _validate_event_id(event_id: str | None, *, default_cause: str) -> str:
    if event_id is None:
        return f"{default_cause}:{uuid4().hex}"
    if not isinstance(event_id, str):
        raise TypeError(f"event_id must be str or None, got {type(event_id).__name__}.")
    cleaned = event_id.strip()
    if not cleaned:
        raise ValueError("event_id must be non-empty when provided.")
    if len(cleaned) > MAX_EVENT_ID_LEN:
        raise ValueError(
            f"event_id must be at most {MAX_EVENT_ID_LEN} characters, got {len(cleaned)}."
        )
    return cleaned


def _validate_optional_positive_int(value: int | None, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(
            f"{field_name} must be an int or None, got {type(value).__name__}."
        )
    if value < 1:
        raise ValueError(f"{field_name} must be >= 1, got {value}.")
    return value


def _validate_as_of_date(as_of_date: date | None) -> date | None:
    if as_of_date is None:
        return None
    if not isinstance(as_of_date, date) or isinstance(as_of_date, datetime):
        raise TypeError(
            f"as_of_date must be datetime.date or None, got {type(as_of_date).__name__}."
        )
    return as_of_date


_FORBIDDEN_PRIVATE_TOKENS: frozenset[str] = frozenset(
    {
        "note",
        "notes",
        "reason",
        "reasons",
        "address",
        "addresses",
        "email",
        "emails",
        "phone",
        "pin",
        "passcode",
        "password",
        "secret",
        "token",
    }
)


def _check_no_forbidden_keys(obj: object, *, path: str) -> None:
    if isinstance(obj, Mapping):
        for raw_key, val in obj.items():
            if not isinstance(raw_key, str) or not raw_key.strip():
                raise ValueError(f"{path} keys must be non-empty strings.")
            key_lower = raw_key.strip().lower()
            key_tokens = {tok for tok in key_lower.replace("-", "_").split("_") if tok}
            if key_lower in _FORBIDDEN_PRIVATE_KEYS or (
                key_tokens & _FORBIDDEN_PRIVATE_TOKENS
            ):
                raise ValueError(
                    f"Forbidden private/free-text key {raw_key!r} is not permitted "
                    "in ranking_snapshots payloads."
                )
            _check_no_forbidden_keys(val, path=f"{path}.{raw_key}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _check_no_forbidden_keys(item, path=f"{path}[{idx}]")


def _validate_input_summary_extra(
    extra: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if extra is None:
        return {}
    if not isinstance(extra, Mapping):
        raise TypeError(
            f"input_summary_extra must be a Mapping or None, got {type(extra).__name__}."
        )
    _check_no_forbidden_keys(extra, path="input_summary_extra")
    sanitized: dict[str, Any] = {}
    for raw_key, val in extra.items():
        clean_key = raw_key.strip()
        if clean_key in _CORE_INPUT_SUMMARY_KEYS:
            raise ValueError(
                f"input_summary_extra key {clean_key!r} collides with a core summary field."
            )
        sanitized[clean_key] = val
    try:
        json.dumps(sanitized, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"input_summary_extra must be strictly JSON-serializable without NaN/Inf: {exc}"
        ) from exc
    return sanitized


def _serialize_weights(
    *,
    ranking_mode: str,
    policy: RankingPolicyConfig,
    metrics: Sequence[RankingMetricSpec],
) -> dict[str, Any]:
    """Serializes active mode weights and full metric/scorecard weight definitions."""
    ordered_metrics = sorted(metrics, key=lambda m: (m.display_order, m.metric_key))
    return {
        "mode": ranking_mode,
        "legacy_metrics": [
            {
                "metric_key": m.metric_key,
                "display_name": m.display_name,
                "weight": m.weight,
                "direction": m.direction,
                "normalization_mode": m.normalization_mode,
                "is_builtin": m.is_builtin,
                "is_active": m.is_active,
                "display_order": m.display_order,
            }
            for m in ordered_metrics
        ],
        "scorecard_weights": {
            "credited_drive_score": str(
                policy.scorecard_drive_weight.quantize(_WEIGHT_QUANT)
            ),
            "on_time_pct": str(policy.scorecard_on_time_weight.quantize(_WEIGHT_QUANT)),
            "pooled_speeding_pct": str(
                policy.scorecard_speed_weight.quantize(_WEIGHT_QUANT)
            ),
            "target_attainment_pct": str(
                policy.scorecard_target_weight.quantize(_WEIGHT_QUANT)
            ),
            "short_shift_rate_pct": str(
                policy.scorecard_incomplete_weight.quantize(_WEIGHT_QUANT)
            ),
        },
    }


def _serialize_metric_contribution(c: MetricContribution) -> dict[str, Any]:
    return {
        "metric_key": c.metric_key,
        "display_name": c.display_name,
        "direction": c.direction,
        "normalization_mode": c.normalization_mode,
        "configured_weight": c.configured_weight,
        "effective_weight_share": c.effective_weight_share,
        "raw_value": c.raw_value,
        "imputed_value": c.imputed_value,
        "normalized_score": c.normalized_score,
        "weighted_points": c.weighted_points,
        "was_imputed": c.was_imputed,
        "status": c.status,
        "eligible_n": c.eligible_n,
        "provenance": c.provenance,
    }


def _build_driver_entry_dto(
    snap: DriverRankingSnapshot,
) -> RankingDriverSnapshotEntryDTO:
    """Projects a live `DriverRankingSnapshot` into a strict allowlisted snapshot entry DTO."""
    contributions = tuple(
        _serialize_metric_contribution(c) for c in snap.metric_contributions
    )
    skipped = tuple(
        f"{metric_key}:{reason}" for metric_key, reason in snap.skipped_metrics
    )
    return RankingDriverSnapshotEntryDTO(
        driver_name=snap.driver_name,
        shift_type=snap.shift_type,
        tier=snap.tier,
        in_grace_period=snap.in_grace_period,
        computed_shift_rank=snap.computed_shift_rank,
        final_shift_rank=snap.final_shift_rank,
        performance_score=snap.performance_score,
        attendance_reliability_pct=snap.attendance_reliability_pct,
        eff_min_wkly=snap.eff_min_wkly,
        eff_max_wkly=snap.eff_max_wkly,
        hard_min_wkly=snap.hard_min_wkly,
        metric_contributions=contributions,
        skipped_metrics=skipped,
        is_insufficient_data=snap.is_insufficient_data,
    )


def _driver_entry_to_json(entry: RankingDriverSnapshotEntryDTO) -> dict[str, Any]:
    return {
        "driver_name": entry.driver_name,
        "shift_type": entry.shift_type,
        "tier": entry.tier,
        "in_grace_period": entry.in_grace_period,
        "computed_shift_rank": entry.computed_shift_rank,
        "final_shift_rank": entry.final_shift_rank,
        "performance_score": entry.performance_score,
        "attendance_reliability_pct": entry.attendance_reliability_pct,
        "eff_min_wkly": entry.eff_min_wkly,
        "eff_max_wkly": entry.eff_max_wkly,
        "hard_min_wkly": entry.hard_min_wkly,
        "metric_contributions": [dict(c) for c in entry.metric_contributions],
        "skipped_metrics": list(entry.skipped_metrics),
        "is_insufficient_data": entry.is_insufficient_data,
    }


def _driver_entry_from_json(raw: Mapping[str, Any]) -> RankingDriverSnapshotEntryDTO:
    raw_contribs = raw.get("metric_contributions", ())
    if not isinstance(raw_contribs, list):
        raise TypeError("Stored driver entry metric_contributions must be a list.")
    raw_skipped = raw.get("skipped_metrics", ())
    if not isinstance(raw_skipped, list):
        raise TypeError("Stored driver entry skipped_metrics must be a list.")
    return RankingDriverSnapshotEntryDTO(
        driver_name=str(raw["driver_name"]),
        shift_type=str(raw["shift_type"]),
        tier=int(raw["tier"]),
        in_grace_period=bool(raw["in_grace_period"]),
        computed_shift_rank=int(raw["computed_shift_rank"]),
        final_shift_rank=int(raw["final_shift_rank"]),
        performance_score=float(raw["performance_score"]),
        attendance_reliability_pct=float(raw["attendance_reliability_pct"]),
        eff_min_wkly=int(raw["eff_min_wkly"]),
        eff_max_wkly=int(raw["eff_max_wkly"]),
        hard_min_wkly=int(raw["hard_min_wkly"]),
        metric_contributions=tuple(dict(item) for item in raw_contribs),
        skipped_metrics=tuple(str(item) for item in raw_skipped),
        is_insufficient_data=bool(raw.get("is_insufficient_data", False)),
    )


def _snapshot_from_orm(row: RankingSnapshotORM) -> RankingSnapshotDTO:
    created_utc = coerce_db_utc_datetime(row.created_at)
    if created_utc is None:
        raise ValueError(
            f"RankingSnapshotORM(id={row.id}) missing created_at timestamp."
        )
    raw_entries = row.driver_entries_json
    if not isinstance(raw_entries, list):
        raise TypeError(
            f"RankingSnapshotORM(id={row.id}) driver_entries_json must be a list."
        )
    entries = tuple(_driver_entry_from_json(item) for item in raw_entries)
    return RankingSnapshotDTO(
        snapshot_id=int(row.id),
        event_id=str(row.event_id),
        cause=str(row.cause),
        source_import_batch_id=(
            int(row.import_batch_id) if row.import_batch_id is not None else None
        ),
        actor=str(row.actor),
        created_at_utc=created_utc,
        window=DateWindow(
            start_date=row.window_start_date,
            end_date=row.window_end_date,
        ),
        mode=str(row.ranking_mode),
        policy_payload=dict(row.policy_json),
        weights_payload=dict(row.weights_json),
        input_summary_payload=dict(row.input_summary_json),
        driver_entries=entries,
    )


def _is_event_id_unique_violation(exc: IntegrityError) -> bool:
    detail = str(exc.orig).lower() if exc.orig is not None else str(exc).lower()
    return (
        "uq_ranking_snapshots_event_id" in detail
        or "ranking_snapshots.event_id" in detail
        or "unique constraint failed: ranking_snapshots.event_id" in detail
    )


async def _load_active_drivers_in_session(
    session: AsyncSession,
) -> list[DriverProfile]:
    """Loads active `DriverProfileORM` rows in one N+1-free query inside `session`."""
    stmt = (
        select(DriverProfileORM)
        .where(func.lower(func.trim(DriverProfileORM.status)) == "active")
        .options(
            selectinload(DriverProfileORM.available_weekday_rows),
            selectinload(DriverProfileORM.unavailable_day_rows),
            selectinload(DriverProfileORM.preferred_vehicle_rows),
        )
        .order_by(DriverProfileORM.roster_order.asc(), DriverProfileORM.name.asc())
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [row.to_domain() for row in rows]


async def append_ranking_snapshot_in_session(
    session: AsyncSession,
    *,
    cause: str,
    auth_context: AuthContext | None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    event_id: str | None = None,
    import_batch_id: int | None = None,
    input_summary_extra: Mapping[str, Any] | None = None,
) -> RankingSnapshotDTO:
    """Appends one immutable `ranking_snapshots` row inside the caller's transaction.

    - Enforces `require_explicit_manager(auth_context)` BEFORE any SQL executes.
    - Strictly INSERT-only: rejects duplicate `event_id` via `RankingSnapshotConflictError`
      without updating or overwriting any existing snapshot row.
    - Never commits on its own (`session.add(...)` + `await session.flush()` only), so
      any failure in the caller or in this insert rolls back atomically.
    - Reuses `load_ranking_inputs_in_session` + `evaluate_driver_rankings` without
      duplicating ranking math or embedding manager notes, exception reasons, or addresses.
    """
    ctx = require_explicit_manager(auth_context)
    clean_cause = _validate_cause(cause)
    resolved_event_id = _validate_event_id(event_id, default_cause=clean_cause)
    resolved_batch_id = _validate_optional_positive_int(
        import_batch_id, "import_batch_id"
    )
    resolved_as_of = _validate_as_of_date(as_of_date)
    extra_summary = _validate_input_summary_extra(input_summary_extra)
    actor = format_manager_actor(ctx)

    existing_id = (
        await session.execute(
            select(RankingSnapshotORM.id).where(
                RankingSnapshotORM.event_id == resolved_event_id
            )
        )
    ).scalar_one_or_none()
    if existing_id is not None:
        raise RankingSnapshotConflictError(
            f"Ranking snapshot event_id {resolved_event_id!r} already exists; "
            "ranking_snapshots is strictly append-only and cannot be overwritten."
        )

    driver_list = (
        list(drivers)
        if drivers is not None
        else await _load_active_drivers_in_session(session)
    )

    inputs = await load_ranking_inputs_in_session(
        session,
        driver_list,
        auth_context=ctx,
        as_of_date=resolved_as_of,
        seed_defaults=False,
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

    ranking_mode = (
        "scorecard" if inputs.policy.use_scorecard_ranking_inputs else "legacy"
    )
    entry_dtos = tuple(
        sorted(
            (_build_driver_entry_dto(snap) for snap in snapshots.values()),
            key=lambda e: (
                shift_sort_key(e.shift_type),
                e.final_shift_rank,
                e.computed_shift_rank,
                e.driver_name.lower(),
            ),
        )
    )

    policy_payload = serialize_ranking_policy(inputs.policy)
    weights_payload = _serialize_weights(
        ranking_mode=ranking_mode,
        policy=inputs.policy,
        metrics=inputs.metrics,
    )
    input_summary_payload: dict[str, Any] = {
        "as_of_date": inputs.as_of_date.isoformat(),
        "window_start_date": inputs.window.start_date.isoformat(),
        "window_end_date": inputs.window.end_date.isoformat(),
        "ranking_mode": ranking_mode,
        "active_driver_count": len(entry_dtos),
        "tier1_driver_count": sum(1 for e in entry_dtos if e.tier == 1),
        "tier2_driver_count": sum(1 for e in entry_dtos if e.tier == 2),
        "grace_period_driver_count": sum(1 for e in entry_dtos if e.in_grace_period),
        "insufficient_data_driver_count": sum(
            1 for e in entry_dtos if e.is_insufficient_data
        ),
        "manual_override_count": sum(
            1 for s in snapshots.values() if s.is_manually_overridden
        ),
        "active_metric_count": sum(1 for m in inputs.metrics if m.is_active),
        "custom_value_count": len(inputs.custom_values),
        "attendance_driver_count": len(inputs.attendance_by_driver),
        "scorecard_driver_count": (
            len(inputs.scorecard_inputs) if inputs.scorecard_inputs is not None else 0
        ),
        **extra_summary,
    }
    driver_entries_json = [_driver_entry_to_json(entry) for entry in entry_dtos]
    created_at_utc = datetime.now(UTC)

    # Pre-validate the full DTO contract before inserting ORM row
    RankingSnapshotDTO(
        event_id=resolved_event_id,
        cause=clean_cause,
        actor=actor,
        created_at_utc=created_at_utc,
        window=inputs.window,
        mode=ranking_mode,
        policy_payload=policy_payload,
        weights_payload=weights_payload,
        input_summary_payload=input_summary_payload,
        driver_entries=entry_dtos,
        snapshot_id=None,
        source_import_batch_id=resolved_batch_id,
    )

    row = RankingSnapshotORM(
        event_id=resolved_event_id,
        cause=clean_cause,
        import_batch_id=resolved_batch_id,
        actor=actor,
        created_at=created_at_utc,
        window_start_date=inputs.window.start_date,
        window_end_date=inputs.window.end_date,
        ranking_mode=ranking_mode,
        policy_json=policy_payload,
        weights_json=weights_payload,
        input_summary_json=input_summary_payload,
        driver_entries_json=driver_entries_json,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError as exc:
        if _is_event_id_unique_violation(exc):
            raise RankingSnapshotConflictError(
                f"Ranking snapshot event_id {resolved_event_id!r} already exists; "
                "ranking_snapshots is strictly append-only and cannot be overwritten."
            ) from exc
        raise

    return _snapshot_from_orm(row)


async def list_ranking_snapshots_in_session(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None,
    limit: int = 50,
    offset: int = 0,
    cause: str | None = None,
    ranking_mode: str | None = None,
    import_batch_id: int | None = None,
) -> list[RankingSnapshotDTO]:
    """Lists immutable ranking snapshots newest-first inside an existing session (read-only)."""
    require_explicit_manager(auth_context)
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not (1 <= limit <= MAX_LIST_LIMIT)
    ):
        raise ValueError(
            f"limit must be an int between 1 and {MAX_LIST_LIMIT}, got {limit!r}."
        )
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError(f"offset must be an int >= 0, got {offset!r}.")
    clean_cause = _validate_cause(cause) if cause is not None else None
    clean_mode: str | None = None
    if ranking_mode is not None:
        if (
            not isinstance(ranking_mode, str)
            or ranking_mode.strip() not in VALID_RANKING_MODES
        ):
            raise ValueError(
                f"ranking_mode must be one of {sorted(VALID_RANKING_MODES)}, got {ranking_mode!r}."
            )
        clean_mode = ranking_mode.strip()
    clean_batch_id = _validate_optional_positive_int(import_batch_id, "import_batch_id")

    stmt = select(RankingSnapshotORM)
    if clean_cause is not None:
        stmt = stmt.where(RankingSnapshotORM.cause == clean_cause)
    if clean_mode is not None:
        stmt = stmt.where(RankingSnapshotORM.ranking_mode == clean_mode)
    if clean_batch_id is not None:
        stmt = stmt.where(RankingSnapshotORM.import_batch_id == clean_batch_id)

    stmt = (
        stmt.order_by(
            RankingSnapshotORM.created_at.desc(),
            RankingSnapshotORM.id.desc(),
        )
        .offset(offset)
        .limit(limit)
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [_snapshot_from_orm(row) for row in rows]


async def list_ranking_snapshots(
    *,
    auth_context: AuthContext | None,
    limit: int = 50,
    offset: int = 0,
    cause: str | None = None,
    ranking_mode: str | None = None,
    import_batch_id: int | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> list[RankingSnapshotDTO]:
    """Manager-only read-only listing of immutable ranking snapshots newest-first."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> list[RankingSnapshotDTO]:
        return await list_ranking_snapshots_in_session(
            db,
            auth_context=ctx,
            limit=limit,
            offset=offset,
            cause=cause,
            ranking_mode=ranking_mode,
            import_batch_id=import_batch_id,
        )

    return await run_read_session(_op, session=session, session_factory=session_factory)


async def get_ranking_snapshot_in_session(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None,
    snapshot_id: int | None = None,
    event_id: str | None = None,
) -> RankingSnapshotDTO | None:
    """Fetches a single immutable ranking snapshot by `snapshot_id` OR `event_id` (read-only)."""
    require_explicit_manager(auth_context)
    if (snapshot_id is None) == (event_id is None):
        raise ValueError("Exactly one of snapshot_id or event_id must be provided.")

    if snapshot_id is not None:
        clean_id = _validate_optional_positive_int(snapshot_id, "snapshot_id")
        assert clean_id is not None
        row = await session.get(RankingSnapshotORM, clean_id)
        return _snapshot_from_orm(row) if row is not None else None

    assert event_id is not None
    if not isinstance(event_id, str) or not event_id.strip():
        raise ValueError("event_id must be a non-empty string.")
    stmt = select(RankingSnapshotORM).where(
        RankingSnapshotORM.event_id == event_id.strip()
    )
    row = (await session.execute(stmt)).scalars().first()
    return _snapshot_from_orm(row) if row is not None else None


async def get_ranking_snapshot(
    *,
    auth_context: AuthContext | None,
    snapshot_id: int | None = None,
    event_id: str | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> RankingSnapshotDTO | None:
    """Manager-only read-only fetch of one immutable ranking snapshot by ID or `event_id`."""
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> RankingSnapshotDTO | None:
        return await get_ranking_snapshot_in_session(
            db,
            auth_context=ctx,
            snapshot_id=snapshot_id,
            event_id=event_id,
        )

    return await run_read_session(_op, session=session, session_factory=session_factory)
