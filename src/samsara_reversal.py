"""Samsara import batch reversal safety evaluation & atomic execution (`D-008`, `D-014i`, Task 27).

Provides:
- Read-only reversal safety verification (`evaluate_batch_reversal_safety_in_session` &
  `evaluate_batch_reversal_safety`): validates live versions, owning batches, canonical
  after-images (reusing `serialize_shift_record_snapshot`), restore-ready `before_json`,
  and transitive committed-batch dependency graphs (`blocking_batch_ids`,
  `recommended_safe_order`).
- Atomic, D-008-locked reversal execution (`reverse_samsara_import_batch_in_session` &
  `reverse_samsara_import_batch`): reverses ONLY the target batch's owned shift inserts
  and updates in reverse `sequence_no` order while preserving all non-owned records
  (mappings, archived drivers, performance exceptions + `logical_shift_key` + audit logs,
  coaching, frozen reviews, prior ranking snapshots, shift revisions, and published
  schedules), marks the batch `rolled_back`, appends ONE `CAUSE_SAMSARA_REVERSAL` ranking
  snapshot in the SAME transaction, and invalidates cached views strictly post-commit.

Zero `streamlit` imports.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.attendance_time import coerce_db_utc_datetime
from src.auth import AuthContext, format_manager_actor, require_explicit_manager
from src.database import (
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SamsaraShiftRevisionORM,
    get_db_session,
    init_db,
)
from src.models import DriverProfile
from src.performance_models import RankingSnapshotDTO
from src.ranking_history_store import (
    CAUSE_SAMSARA_REVERSAL,
    MAX_EVENT_ID_LEN,
    append_ranking_snapshot_in_session,
)
from src.ranking_store import _acquire_d008_system_lock
from src.samsara_import_service import (
    _bump_samsara_import_cache_epoch,
    get_samsara_import_cache_epoch,
)
from src.samsara_import_store import (
    ImportBatchStatus,
    SessionFactory,
    apply_batch_shift_reversals_in_session,
    mark_import_batch_rolled_back_in_session,
    run_import_read_session,
    serialize_shift_record_snapshot,
)

__all__ = [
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
]

_SQL_IN_CHUNK_SIZE: int = 500
_MIN_UTC_DATETIME: datetime = datetime(1970, 1, 1, tzinfo=UTC)

_REQUIRED_SHIFT_SNAPSHOT_KEYS: frozenset[str] = frozenset(
    {
        "id",
        "canonical_driver_key",
        "shift_date",
        "on_duty_start_at",
        "first_drive_departure_at",
        "last_drive_return_at",
        "off_duty_at",
        "driving_seconds",
        "break_seconds",
        "speeding_seconds",
        "on_duty_seconds",
        "speed_tracked_seconds",
        "displayed_speeding_pct",
        "duty_record_incomplete",
        "quality_codes_json",
        "data_notes_sanitized",
        "samsara_shift_id",
        "natural_shift_key",
        "source_import_batch_id",
        "last_updated_batch_id",
        "version",
    }
)


def _validate_positive_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field_name} must be an int >= 1, got {value!r}.")
    return value


def _validate_non_negative_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be an int >= 0, got {value!r}.")
    return value


def _validate_optional_positive_int(value: object, field_name: str) -> int | None:
    if value is None:
        return None
    return _validate_positive_int(value, field_name)


def _validate_non_empty_str(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string.")
    return value.strip()


@dataclass(frozen=True)
class ReversalConflictItem:
    """Single shift-level conflict preventing safe reversal of a Samsara import batch."""

    logical_shift_key: str
    shift_record_id: int | None
    operation: str
    expected_version: int
    current_version: int | None
    blocking_batch_id: int | None
    reason: str

    def __post_init__(self) -> None:
        clean_key = _validate_non_empty_str(self.logical_shift_key, "logical_shift_key")
        clean_op = _validate_non_empty_str(self.operation, "operation")
        clean_reason = _validate_non_empty_str(self.reason, "reason")
        shift_id = _validate_optional_positive_int(
            self.shift_record_id, "shift_record_id"
        )
        exp_ver = _validate_positive_int(self.expected_version, "expected_version")
        cur_ver = _validate_optional_positive_int(
            self.current_version, "current_version"
        )
        blk_id = _validate_optional_positive_int(
            self.blocking_batch_id, "blocking_batch_id"
        )
        object.__setattr__(self, "logical_shift_key", clean_key)
        object.__setattr__(self, "shift_record_id", shift_id)
        object.__setattr__(self, "operation", clean_op)
        object.__setattr__(self, "expected_version", exp_ver)
        object.__setattr__(self, "current_version", cur_ver)
        object.__setattr__(self, "blocking_batch_id", blk_id)
        object.__setattr__(self, "reason", clean_reason)


@dataclass(frozen=True)
class BatchReversalPlan:
    """Read-only reversal safety analysis and safe dependency order for an import batch."""

    batch_id: int
    batch_status: str
    is_already_rolled_back: bool
    can_reverse: bool
    revisions_to_delete_count: int
    revisions_to_restore_count: int
    affected_logical_shift_keys: tuple[str, ...]
    conflicts: tuple[ReversalConflictItem, ...] = ()
    blocking_batch_ids: tuple[int, ...] = ()
    recommended_safe_order: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        valid_batch_id = _validate_positive_int(self.batch_id, "batch_id")
        clean_status = _validate_non_empty_str(self.batch_status, "batch_status")
        if not isinstance(self.is_already_rolled_back, bool):
            raise TypeError("is_already_rolled_back must be a bool.")
        if not isinstance(self.can_reverse, bool):
            raise TypeError("can_reverse must be a bool.")
        del_cnt = _validate_non_negative_int(
            self.revisions_to_delete_count, "revisions_to_delete_count"
        )
        res_cnt = _validate_non_negative_int(
            self.revisions_to_restore_count, "revisions_to_restore_count"
        )
        if not isinstance(self.affected_logical_shift_keys, tuple) or not all(
            isinstance(k, str) and k.strip() for k in self.affected_logical_shift_keys
        ):
            raise TypeError(
                "affected_logical_shift_keys must be a tuple of non-empty strings."
            )
        if not isinstance(self.conflicts, tuple) or not all(
            isinstance(c, ReversalConflictItem) for c in self.conflicts
        ):
            raise TypeError("conflicts must be a tuple of ReversalConflictItem.")
        if not isinstance(self.blocking_batch_ids, tuple) or not all(
            not isinstance(b, bool) and isinstance(b, int) and b >= 1
            for b in self.blocking_batch_ids
        ):
            raise TypeError("blocking_batch_ids must be a tuple of positive ints.")
        if not isinstance(self.recommended_safe_order, tuple) or not all(
            not isinstance(b, bool) and isinstance(b, int) and b >= 1
            for b in self.recommended_safe_order
        ):
            raise TypeError("recommended_safe_order must be a tuple of positive ints.")
        if self.is_already_rolled_back and self.can_reverse:
            raise ValueError(
                "can_reverse must be False when is_already_rolled_back is True."
            )
        if self.conflicts and self.can_reverse:
            raise ValueError("can_reverse must be False when conflicts are present.")

        object.__setattr__(self, "batch_id", valid_batch_id)
        object.__setattr__(self, "batch_status", clean_status)
        object.__setattr__(self, "revisions_to_delete_count", del_cnt)
        object.__setattr__(self, "revisions_to_restore_count", res_cnt)


class BatchReversalError(ValueError):
    """Base domain error for Samsara import batch reversal safety and execution."""


class BatchReversalNotFoundError(BatchReversalError):
    """Raised when the requested Samsara import batch does not exist."""

    def __init__(self, reason: str, *, batch_id: int) -> None:
        valid_id = _validate_positive_int(batch_id, "batch_id")
        clean_reason = reason.strip() if isinstance(reason, str) else ""
        if not clean_reason:
            clean_reason = f"Samsara import batch id={valid_id} was not found."
        super().__init__(clean_reason)
        self.batch_id: int = valid_id


class BatchReversalConflictError(BatchReversalError):
    """Raised when a Samsara import batch cannot be reversed safely due to conflicts."""

    def __init__(self, reason: str, *, plan: BatchReversalPlan) -> None:
        if not isinstance(plan, BatchReversalPlan):
            raise TypeError(
                f"plan must be a BatchReversalPlan, got {type(plan).__name__}."
            )
        clean_reason = reason.strip() if isinstance(reason, str) else ""
        if not clean_reason:
            clean_reason = (
                f"Samsara import batch id={plan.batch_id} has "
                f"{len(plan.conflicts)} reversal conflict(s)."
            )
        super().__init__(clean_reason)
        self.plan: BatchReversalPlan = plan


def _chunked(items: Sequence[Any], size: int = _SQL_IN_CHUNK_SIZE) -> list[list[Any]]:
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


def _parse_finite_decimal_str(raw: object) -> Decimal | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dec = Decimal(raw.strip())
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def _shift_snapshots_match(
    current_snapshot: Mapping[str, Any],
    expected_after: object,
) -> bool:
    """Compares live canonical snapshot against stored `after_json` strictly."""
    if not isinstance(expected_after, Mapping) or not expected_after:
        return False
    if set(current_snapshot.keys()) != set(expected_after.keys()):
        return False

    for key, cur_val in current_snapshot.items():
        exp_val = expected_after[key]
        if key == "displayed_speeding_pct":
            if cur_val is None and exp_val is None:
                continue
            if cur_val is None or exp_val is None:
                return False
            cur_dec = _parse_finite_decimal_str(cur_val)
            exp_dec = _parse_finite_decimal_str(exp_val)
            if cur_dec is None or exp_dec is None or cur_dec != exp_dec:
                return False
            continue
        if key == "quality_codes_json":
            if not isinstance(exp_val, list) or not all(
                isinstance(item, str) for item in exp_val
            ):
                return False
            if cur_val != exp_val:
                return False
            continue
        if type(cur_val) is not type(exp_val) or cur_val != exp_val:
            return False

    return True


def _is_valid_restore_before_json(
    before_json: object,
    *,
    expected_after_version: int,
) -> bool:
    """Validates that an `update` revision's `before_json` is sufficient to restore the row."""
    if not isinstance(before_json, Mapping) or not before_json:
        return False
    if not _REQUIRED_SHIFT_SNAPSHOT_KEYS.issubset(before_json.keys()):
        return False

    prior_version = before_json.get("version")
    if (
        isinstance(prior_version, bool)
        or not isinstance(prior_version, int)
        or prior_version < 1
        or prior_version >= expected_after_version
    ):
        return False

    for id_key in ("source_import_batch_id", "last_updated_batch_id"):
        val = before_json.get(id_key)
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            return False

    for str_key in ("canonical_driver_key", "shift_date", "natural_shift_key"):
        val = before_json.get(str_key)
        if not isinstance(val, str) or not val.strip():
            return False

    for non_neg_key in ("driving_seconds", "break_seconds", "speeding_seconds"):
        val = before_json.get(non_neg_key)
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            return False

    if not isinstance(before_json.get("duty_record_incomplete"), bool):
        return False

    q_codes = before_json.get("quality_codes_json")
    return isinstance(q_codes, list) and all(isinstance(c, str) for c in q_codes)


def _extract_positive_int_from_mapping(
    payload: object,
    key: str,
) -> int | None:
    if not isinstance(payload, Mapping):
        return None
    raw = payload.get(key)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return None
    return raw


@dataclass(frozen=True)
class _PendingConflictSpec:
    logical_shift_key: str
    shift_record_id: int | None
    operation: str
    expected_version: int
    current_version: int | None
    current_last_updated_batch_id: int | None
    kind: str  # "missing_row" | "malformed_after" | "invalid_before" | "version_or_batch_mismatch" | "snapshot_drift" | "samsara_shift_id_collision"
    has_invalid_before_json: bool = False
    sid_collision_batch_id: int | None = None
    sid_collision_value: str | None = None


async def _load_committed_revisions_for_keys(
    session: AsyncSession,
    logical_keys: Sequence[str],
) -> list[tuple[int, datetime | None, str, int]]:
    """Loads `(batch_id, committed_at, logical_shift_key, resulting_version)` for committed batches."""
    if not logical_keys:
        return []
    rows: list[tuple[int, datetime | None, str, int]] = []
    for chunk in _chunked(list(dict.fromkeys(logical_keys))):
        result = (
            await session.execute(
                select(
                    SamsaraShiftRevisionORM.batch_id,
                    SamsaraImportBatchORM.committed_at,
                    SamsaraShiftRevisionORM.logical_shift_key,
                    SamsaraShiftRevisionORM.resulting_version,
                )
                .join(
                    SamsaraImportBatchORM,
                    SamsaraImportBatchORM.id == SamsaraShiftRevisionORM.batch_id,
                )
                .where(
                    SamsaraImportBatchORM.status == ImportBatchStatus.COMMITTED.value,
                    SamsaraShiftRevisionORM.logical_shift_key.in_(chunk),
                )
            )
        ).all()
        for b_id, committed_at, l_key, res_ver in result:
            rows.append(
                (
                    int(b_id),
                    coerce_db_utc_datetime(committed_at),
                    str(l_key),
                    int(res_ver),
                )
            )
    return rows


async def _load_revisions_for_batches(
    session: AsyncSession,
    batch_ids: Sequence[int],
) -> list[tuple[int, str, int, str, object, object]]:
    """Loads `(batch_id, logical_shift_key, resulting_version, operation, before_json, after_json)`."""
    if not batch_ids:
        return []
    rows: list[tuple[int, str, int, str, object, object]] = []
    for chunk in _chunked(list(dict.fromkeys(batch_ids))):
        result = (
            await session.execute(
                select(
                    SamsaraShiftRevisionORM.batch_id,
                    SamsaraShiftRevisionORM.logical_shift_key,
                    SamsaraShiftRevisionORM.resulting_version,
                    SamsaraShiftRevisionORM.operation,
                    SamsaraShiftRevisionORM.before_json,
                    SamsaraShiftRevisionORM.after_json,
                )
                .where(SamsaraShiftRevisionORM.batch_id.in_(chunk))
                .order_by(
                    SamsaraShiftRevisionORM.batch_id.asc(),
                    SamsaraShiftRevisionORM.logical_shift_key.asc(),
                    SamsaraShiftRevisionORM.sequence_no.asc(),
                    SamsaraShiftRevisionORM.id.asc(),
                )
            )
        ).all()
        for b_id, l_key, res_ver, op, before_json, after_json in result:
            rows.append(
                (int(b_id), str(l_key), int(res_ver), str(op), before_json, after_json)
            )
    return rows


def _normalize_optional_sid(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    return cleaned or None


async def _load_committed_revision_chains_for_keys(
    session: AsyncSession,
    logical_keys: Sequence[str],
) -> dict[str, list[tuple[int, datetime | None, int, str, object]]]:
    """Loads committed revisions per key, newest-first by `resulting_version`.

    Returns `{logical_shift_key: [(batch_id, committed_at, resulting_version, operation,
    before_json), ...]}` ordered by `(resulting_version DESC, revision id DESC)`.
    """
    chains: dict[str, list[tuple[int, datetime | None, int, str, object]]] = (
        defaultdict(list)
    )
    if not logical_keys:
        return chains
    for chunk in _chunked(list(dict.fromkeys(logical_keys))):
        result = (
            await session.execute(
                select(
                    SamsaraShiftRevisionORM.logical_shift_key,
                    SamsaraShiftRevisionORM.batch_id,
                    SamsaraImportBatchORM.committed_at,
                    SamsaraShiftRevisionORM.resulting_version,
                    SamsaraShiftRevisionORM.operation,
                    SamsaraShiftRevisionORM.before_json,
                )
                .join(
                    SamsaraImportBatchORM,
                    SamsaraImportBatchORM.id == SamsaraShiftRevisionORM.batch_id,
                )
                .where(
                    SamsaraImportBatchORM.status == ImportBatchStatus.COMMITTED.value,
                    SamsaraShiftRevisionORM.logical_shift_key.in_(chunk),
                )
                .order_by(
                    SamsaraShiftRevisionORM.logical_shift_key.asc(),
                    SamsaraShiftRevisionORM.resulting_version.desc(),
                    SamsaraShiftRevisionORM.id.desc(),
                )
            )
        ).all()
        for l_key, b_id, committed_at, res_ver, op, before_json in result:
            chains[str(l_key)].append(
                (
                    int(b_id),
                    coerce_db_utc_datetime(committed_at),
                    int(res_ver),
                    str(op),
                    before_json,
                )
            )
    return chains


def _sid_holder_introduction_chain(
    revisions_newest_first: Sequence[tuple[int, datetime | None, int, str, object]],
    *,
    holder_sid: str,
    holder_version: int,
    target_batch_id: int,
) -> list[tuple[int, datetime | None]]:
    """Walks committed holder revisions back to the batch that FIRST introduced `holder_sid`.

    Starting at the holder row's live version, collects every committed batch (newest
    first) in the contiguous suffix that kept `holder_sid` on the row, stopping at (and
    including) the revision whose `operation == "insert"` or whose `before_json`
    `samsara_shift_id` differs from `holder_sid` (missing/None/non-mapping -> differs).
    Older batches before the introducing revision are NEVER included.
    """
    chain: list[tuple[int, datetime | None]] = []
    seen: set[int] = set()
    for b_id, committed_at, res_ver, op, before_json in revisions_newest_first:
        if res_ver > holder_version:
            continue
        if b_id == target_batch_id:
            break
        if b_id not in seen:
            seen.add(b_id)
            chain.append((b_id, committed_at))
        if op != "update":
            break
        before_sid = (
            _normalize_optional_sid(before_json.get("samsara_shift_id"))
            if isinstance(before_json, Mapping)
            else None
        )
        if before_sid != holder_sid:
            break
    return chain


def _topological_safe_order(
    *,
    target_batch_id: int,
    dependent_batches: set[int],
    edges: dict[int, set[int]],
    committed_at_by_batch: Mapping[int, datetime | None],
) -> tuple[tuple[int, ...], tuple[int, ...] | None]:
    """Computes newest-first blocking batch IDs and topological safe reversal order.

    Edge `u -> v` means batch `u` must be reversed BEFORE batch `v`.
    Returns `(blocking_batch_ids, full_safe_order_or_none_if_cycle)`.
    """

    def _sort_key(b_id: int) -> tuple[int, datetime, int]:
        # Strictly place non-target batches before target; newest committed_at & highest ID first.
        is_non_target = 1 if b_id != target_batch_id else 0
        ts = committed_at_by_batch.get(b_id) or _MIN_UTC_DATETIME
        return (is_non_target, ts, b_id)

    all_nodes: set[int] = set(dependent_batches) | {target_batch_id}
    in_degree: dict[int, int] = {node: 0 for node in all_nodes}
    adj: dict[int, set[int]] = {node: set() for node in all_nodes}
    for src, targets in edges.items():
        if src not in all_nodes:
            continue
        for dst in targets:
            if dst in all_nodes and dst != src and dst not in adj[src]:
                adj[src].add(dst)
                in_degree[dst] += 1

    ready: list[int] = [node for node, deg in in_degree.items() if deg == 0]
    ordered: list[int] = []
    while ready:
        ready.sort(key=_sort_key, reverse=True)
        current = ready.pop(0)
        ordered.append(current)
        for nxt in adj[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)

    if len(ordered) != len(all_nodes) or ordered[-1] != target_batch_id:
        fallback_blockers = tuple(
            sorted(dependent_batches, key=_sort_key, reverse=True)
        )
        return fallback_blockers, None

    blockers = tuple(b for b in ordered if b != target_batch_id)
    return blockers, tuple(ordered)


async def evaluate_batch_reversal_safety_in_session(
    session: AsyncSession,
    batch_id: int,
    *,
    auth_context: AuthContext | None,
) -> BatchReversalPlan:
    """Evaluates read-only reversal safety & safe dependency order inside `session`.

    - Enforces `require_explicit_manager(auth_context)` and `batch_id >= 1` BEFORE ANY SQL.
    - Performs ZERO database writes.
    """
    # 1. Fail-closed RBAC & input validation BEFORE ANY SQL.
    require_explicit_manager(auth_context)
    valid_batch_id = _validate_positive_int(batch_id, "batch_id")

    # 2. Load target import batch row.
    batch_row = (
        (
            await session.execute(
                select(SamsaraImportBatchORM).where(
                    SamsaraImportBatchORM.id == valid_batch_id
                )
            )
        )
        .scalars()
        .first()
    )
    if batch_row is None:
        raise BatchReversalNotFoundError(
            f"Samsara import batch id={valid_batch_id} was not found.",
            batch_id=valid_batch_id,
        )

    batch_status = str(batch_row.status)
    if batch_status == ImportBatchStatus.PREVIEW.value:
        raise BatchReversalError(
            f"Samsara import batch id={valid_batch_id} has status='preview' and "
            "was never committed; only committed batches can be reversed."
        )
    if batch_status == ImportBatchStatus.ROLLED_BACK.value:
        return BatchReversalPlan(
            batch_id=valid_batch_id,
            batch_status=batch_status,
            is_already_rolled_back=True,
            can_reverse=False,
            revisions_to_delete_count=0,
            revisions_to_restore_count=0,
            affected_logical_shift_keys=(),
            conflicts=(),
            blocking_batch_ids=(),
            recommended_safe_order=(),
        )
    if batch_status != ImportBatchStatus.COMMITTED.value:
        raise BatchReversalError(
            f"Samsara import batch id={valid_batch_id} has unsupported "
            f"status={batch_status!r}."
        )

    # 3. Load all revisions for target batch ordered deterministically.
    revisions = (
        (
            await session.execute(
                select(SamsaraShiftRevisionORM)
                .where(SamsaraShiftRevisionORM.batch_id == valid_batch_id)
                .order_by(
                    SamsaraShiftRevisionORM.sequence_no.asc(),
                    SamsaraShiftRevisionORM.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    if not revisions:
        return BatchReversalPlan(
            batch_id=valid_batch_id,
            batch_status=batch_status,
            is_already_rolled_back=False,
            can_reverse=True,
            revisions_to_delete_count=0,
            revisions_to_restore_count=0,
            affected_logical_shift_keys=(),
            conflicts=(),
            blocking_batch_ids=(),
            recommended_safe_order=(valid_batch_id,),
        )

    revisions_by_key: dict[str, list[SamsaraShiftRevisionORM]] = {}
    for rev in revisions:
        revisions_by_key.setdefault(str(rev.logical_shift_key), []).append(rev)

    affected_keys = tuple(revisions_by_key.keys())
    revisions_to_delete_count = sum(
        1 for key_revs in revisions_by_key.values() if key_revs[0].operation == "insert"
    )
    revisions_to_restore_count = sum(
        1 for key_revs in revisions_by_key.values() if key_revs[0].operation == "update"
    )

    # 4. Batch-load current live shift rows by natural_shift_key (O(1) bounded queries).
    current_by_key: dict[str, SamsaraShiftRecordORM] = {}
    for chunk in _chunked(affected_keys):
        shift_rows = (
            (
                await session.execute(
                    select(SamsaraShiftRecordORM).where(
                        SamsaraShiftRecordORM.natural_shift_key.in_(chunk)
                    )
                )
            )
            .scalars()
            .all()
        )
        for s_row in shift_rows:
            current_by_key[str(s_row.natural_shift_key)] = s_row

    # Defensive check for rows whose natural_shift_key was mutated out-of-band while keeping id.
    missing_after_ids: list[int] = []
    after_id_by_missing_key: dict[str, int] = {}
    for logical_key, key_revs in revisions_by_key.items():
        if logical_key not in current_by_key:
            after_id = _extract_positive_int_from_mapping(key_revs[-1].after_json, "id")
            if after_id is not None:
                missing_after_ids.append(after_id)
                after_id_by_missing_key[logical_key] = after_id

    current_by_id: dict[int, SamsaraShiftRecordORM] = {}
    if missing_after_ids:
        for id_chunk in _chunked(missing_after_ids):
            id_rows = (
                (
                    await session.execute(
                        select(SamsaraShiftRecordORM).where(
                            SamsaraShiftRecordORM.id.in_(id_chunk)
                        )
                    )
                )
                .scalars()
                .all()
            )
            for s_row in id_rows:
                current_by_id[int(s_row.id)] = s_row

    # 5. Evaluate each affected logical shift key against version, batch owner, after-image, & before-image.
    pending_conflicts: list[_PendingConflictSpec] = []
    expected_version_by_key: dict[str, int] = {}
    restore_sid_checks: dict[
        str, tuple[str, int, int, int, int, str]
    ] = {}  # before_sid -> (logical_key, cur_id, cur_ver, expected_ver, cur_batch_id, operation)

    for logical_key, key_revs in revisions_by_key.items():
        first_rev = key_revs[0]
        last_rev = key_revs[-1]
        expected_version = int(last_rev.resulting_version)
        expected_version_by_key[logical_key] = expected_version
        operation = str(first_rev.operation)

        current_row = current_by_key.get(logical_key)
        fallback_id_row = (
            current_by_id.get(after_id_by_missing_key[logical_key])
            if current_row is None and logical_key in after_id_by_missing_key
            else None
        )

        if current_row is None:
            if fallback_id_row is not None:
                pending_conflicts.append(
                    _PendingConflictSpec(
                        logical_shift_key=logical_key,
                        shift_record_id=int(fallback_id_row.id),
                        operation=operation,
                        expected_version=expected_version,
                        current_version=int(fallback_id_row.version),
                        current_last_updated_batch_id=int(
                            fallback_id_row.last_updated_batch_id
                        ),
                        kind="snapshot_drift",
                    )
                )
            else:
                pending_conflicts.append(
                    _PendingConflictSpec(
                        logical_shift_key=logical_key,
                        shift_record_id=None,
                        operation=operation,
                        expected_version=expected_version,
                        current_version=None,
                        current_last_updated_batch_id=None,
                        kind="missing_row",
                    )
                )
            continue

        cur_id = int(current_row.id)
        cur_ver = int(current_row.version)
        cur_batch_id = int(current_row.last_updated_batch_id)

        if not isinstance(last_rev.after_json, Mapping) or not last_rev.after_json:
            pending_conflicts.append(
                _PendingConflictSpec(
                    logical_shift_key=logical_key,
                    shift_record_id=cur_id,
                    operation=operation,
                    expected_version=expected_version,
                    current_version=cur_ver,
                    current_last_updated_batch_id=cur_batch_id,
                    kind="malformed_after",
                )
            )
            continue

        has_invalid_before = (
            first_rev.operation == "update"
            and not _is_valid_restore_before_json(
                first_rev.before_json,
                expected_after_version=int(first_rev.resulting_version),
            )
        )

        version_or_owner_mismatch = (
            cur_ver != expected_version or cur_batch_id != valid_batch_id
        )
        if version_or_owner_mismatch:
            pending_conflicts.append(
                _PendingConflictSpec(
                    logical_shift_key=logical_key,
                    shift_record_id=cur_id,
                    operation=operation,
                    expected_version=expected_version,
                    current_version=cur_ver,
                    current_last_updated_batch_id=cur_batch_id,
                    kind="version_or_batch_mismatch",
                    has_invalid_before_json=has_invalid_before,
                )
            )
            # If this batch ALSO cleared/changed a `samsara_shift_id` that another live
            # shift now holds, include that holder chain even when a later batch also
            # edited this shift (e.g. E updated drive time while C->D reused SH-100).
            if (
                not has_invalid_before
                and first_rev.operation == "update"
                and isinstance(first_rev.before_json, Mapping)
            ):
                before_sid = _normalize_optional_sid(
                    first_rev.before_json.get("samsara_shift_id")
                )
                after_sid = _normalize_optional_sid(
                    last_rev.after_json.get("samsara_shift_id")
                )
                if before_sid is not None and before_sid != after_sid:
                    restore_sid_checks[before_sid] = (
                        logical_key,
                        cur_id,
                        cur_ver,
                        expected_version,
                        cur_batch_id,
                        operation,
                    )
            continue

        live_snapshot = serialize_shift_record_snapshot(current_row)
        if not _shift_snapshots_match(live_snapshot, last_rev.after_json):
            pending_conflicts.append(
                _PendingConflictSpec(
                    logical_shift_key=logical_key,
                    shift_record_id=cur_id,
                    operation=operation,
                    expected_version=expected_version,
                    current_version=cur_ver,
                    current_last_updated_batch_id=cur_batch_id,
                    kind="snapshot_drift",
                    has_invalid_before_json=has_invalid_before,
                )
            )
            continue

        if has_invalid_before:
            pending_conflicts.append(
                _PendingConflictSpec(
                    logical_shift_key=logical_key,
                    shift_record_id=cur_id,
                    operation=operation,
                    expected_version=expected_version,
                    current_version=cur_ver,
                    current_last_updated_batch_id=cur_batch_id,
                    kind="invalid_before",
                    has_invalid_before_json=True,
                )
            )
            continue

        if first_rev.operation == "update" and isinstance(
            first_rev.before_json, Mapping
        ):
            raw_before_sid = first_rev.before_json.get("samsara_shift_id")
            before_sid = (
                str(raw_before_sid).strip()
                if isinstance(raw_before_sid, str) and raw_before_sid.strip()
                else None
            )
            if before_sid is not None and before_sid != current_row.samsara_shift_id:
                restore_sid_checks[before_sid] = (
                    logical_key,
                    cur_id,
                    cur_ver,
                    expected_version,
                    cur_batch_id,
                    operation,
                )

    # 5b. Guard against `uq_samsara_shift_records_samsara_id` collisions when restoring
    # a previously cleared/changed `samsara_shift_id` that another live shift now owns.
    sid_blocking_batches: dict[int, datetime | None] = {}
    # Ordered dependency edges `newer -> older` across a reused-SID holder's revision chain.
    sid_chain_edges: list[tuple[int, int]] = []
    if restore_sid_checks:
        sid_holders: list[tuple[str, SamsaraShiftRecordORM]] = []
        for sid_chunk in _chunked(list(restore_sid_checks.keys())):
            holder_rows = (
                (
                    await session.execute(
                        select(SamsaraShiftRecordORM).where(
                            SamsaraShiftRecordORM.samsara_shift_id.in_(sid_chunk)
                        )
                    )
                )
                .scalars()
                .all()
            )
            for h_row in holder_rows:
                h_sid = str(h_row.samsara_shift_id or "")
                check = restore_sid_checks.get(h_sid)
                if check is not None and int(h_row.id) != check[1]:
                    sid_holders.append((h_sid, h_row))

        if sid_holders:
            holder_batch_ids = sorted(
                {int(h_row.last_updated_batch_id) for _, h_row in sid_holders}
            )
            holder_batches_by_id: dict[int, SamsaraImportBatchORM] = {}
            for b_chunk in _chunked(holder_batch_ids):
                b_rows = (
                    (
                        await session.execute(
                            select(SamsaraImportBatchORM).where(
                                SamsaraImportBatchORM.id.in_(b_chunk)
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for b_row in b_rows:
                    holder_batches_by_id[int(b_row.id)] = b_row

            holder_chains = await _load_committed_revision_chains_for_keys(
                session,
                sorted({str(h_row.natural_shift_key) for _, h_row in sid_holders}),
            )

            for h_sid, h_row in sid_holders:
                (
                    logical_key,
                    cur_id,
                    cur_ver,
                    expected_version,
                    cur_batch_id,
                    operation,
                ) = restore_sid_checks[h_sid]
                h_batch_id = int(h_row.last_updated_batch_id)
                h_batch = holder_batches_by_id.get(h_batch_id)
                is_committed_other = (
                    h_batch is not None
                    and h_batch_id != valid_batch_id
                    and str(h_batch.status) == ImportBatchStatus.COMMITTED.value
                )
                if is_committed_other and h_batch is not None:
                    sid_blocking_batches[h_batch_id] = coerce_db_utc_datetime(
                        h_batch.committed_at
                    )
                    # Walk back through EVERY committed batch that kept `h_sid` on the
                    # holder row down to the batch that first introduced it, so the safe
                    # order reverses the whole chain (e.g. D then C) before this batch.
                    chain = _sid_holder_introduction_chain(
                        holder_chains.get(str(h_row.natural_shift_key), ()),
                        holder_sid=h_sid,
                        holder_version=int(h_row.version),
                        target_batch_id=valid_batch_id,
                    )
                    prev_chain_id = h_batch_id
                    for chain_b_id, chain_committed_at in chain:
                        sid_blocking_batches.setdefault(chain_b_id, chain_committed_at)
                        if chain_b_id != prev_chain_id:
                            sid_chain_edges.append((prev_chain_id, chain_b_id))
                        prev_chain_id = chain_b_id
                    blocker_id: int | None = h_batch_id
                else:
                    blocker_id = None
                pending_conflicts.append(
                    _PendingConflictSpec(
                        logical_shift_key=logical_key,
                        shift_record_id=cur_id,
                        operation=operation,
                        expected_version=expected_version,
                        current_version=cur_ver,
                        current_last_updated_batch_id=cur_batch_id,
                        kind="samsara_shift_id_collision",
                        sid_collision_batch_id=blocker_id,
                        sid_collision_value=h_sid,
                    )
                )

    # Happy path: zero conflicts — return immediately without dependency-graph queries.
    if not pending_conflicts:
        return BatchReversalPlan(
            batch_id=valid_batch_id,
            batch_status=batch_status,
            is_already_rolled_back=False,
            can_reverse=True,
            revisions_to_delete_count=revisions_to_delete_count,
            revisions_to_restore_count=revisions_to_restore_count,
            affected_logical_shift_keys=affected_keys,
            conflicts=(),
            blocking_batch_ids=(),
            recommended_safe_order=(valid_batch_id,),
        )

    # 6. Resolve later committed batches & transitive dependency graph for conflicting keys.
    conflicting_keys = [spec.logical_shift_key for spec in pending_conflicts]
    committed_rows_for_conflicts = await _load_committed_revisions_for_keys(
        session, conflicting_keys
    )

    committed_at_by_batch: dict[int, datetime | None] = {
        valid_batch_id: coerce_db_utc_datetime(batch_row.committed_at)
    }
    later_committed_by_key: dict[str, list[tuple[int, int]]] = defaultdict(list)
    edges: dict[int, set[int]] = defaultdict(set)
    dependent_batches: set[int] = set()

    for (
        other_batch_id,
        other_committed_at,
        l_key,
        other_ver,
    ) in committed_rows_for_conflicts:
        committed_at_by_batch[other_batch_id] = other_committed_at
        if other_batch_id == valid_batch_id:
            continue
        if other_ver > expected_version_by_key[l_key]:
            later_committed_by_key[l_key].append((other_batch_id, other_ver))
            edges[other_batch_id].add(valid_batch_id)
            dependent_batches.add(other_batch_id)

    for sid_b_id, sid_b_committed_at in sid_blocking_batches.items():
        committed_at_by_batch[sid_b_id] = sid_b_committed_at
        edges[sid_b_id].add(valid_batch_id)
        dependent_batches.add(sid_b_id)
    for newer_b_id, older_b_id in sid_chain_edges:
        edges[newer_b_id].add(older_b_id)

    # Bounded wave BFS for transitive committed batch dependencies (e.g. A->S1<-B and B->S2<-C),
    # including transitive `samsara_shift_id` restore collisions when reversing an intermediate batch.
    has_unresolvable_conflict = False
    expanded_batches: set[int] = {valid_batch_id}
    frontier: set[int] = set(dependent_batches)
    while frontier:
        wave = sorted(frontier - expanded_batches)
        if not wave:
            break
        expanded_batches.update(wave)
        frontier = set()

        wave_revs = await _load_revisions_for_batches(session, wave)
        wave_max_ver: dict[tuple[int, str], int] = {}
        wave_first_op_before: dict[tuple[int, str], tuple[str, object]] = {}
        wave_last_after: dict[tuple[int, str], object] = {}
        wave_keys_by_batch: dict[int, set[str]] = defaultdict(set)
        all_wave_keys: set[str] = set()
        for b_id, l_key, res_ver, op, before_json, after_json in wave_revs:
            pair = (b_id, l_key)
            prev = wave_max_ver.get(pair, 0)
            if res_ver > prev:
                wave_max_ver[pair] = res_ver
            if pair not in wave_first_op_before:
                wave_first_op_before[pair] = (op, before_json)
            wave_last_after[pair] = after_json
            wave_keys_by_batch[b_id].add(l_key)
            all_wave_keys.add(l_key)

        if not all_wave_keys:
            continue

        related_committed = await _load_committed_revisions_for_keys(
            session, sorted(all_wave_keys)
        )
        related_by_key: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for other_b_id, other_committed_at, l_key, other_ver in related_committed:
            committed_at_by_batch[other_b_id] = other_committed_at
            related_by_key[l_key].append((other_b_id, other_ver))

        wave_sid_checks: dict[str, list[tuple[int, str]]] = defaultdict(list)
        for b_id in wave:
            for l_key in wave_keys_by_batch[b_id]:
                b_ver = wave_max_ver[(b_id, l_key)]
                for other_b_id, other_ver in related_by_key[l_key]:
                    if other_b_id == b_id:
                        continue
                    if other_ver > b_ver:
                        edges[other_b_id].add(b_id)
                        if other_b_id != valid_batch_id:
                            dependent_batches.add(other_b_id)
                            if other_b_id not in expanded_batches:
                                frontier.add(other_b_id)
                first_op, first_before = wave_first_op_before[(b_id, l_key)]
                if first_op == "update" and isinstance(first_before, Mapping):
                    before_sid = _normalize_optional_sid(
                        first_before.get("samsara_shift_id")
                    )
                    last_after = wave_last_after.get((b_id, l_key))
                    after_sid = (
                        _normalize_optional_sid(last_after.get("samsara_shift_id"))
                        if isinstance(last_after, Mapping)
                        else None
                    )
                    if before_sid is not None and before_sid != after_sid:
                        wave_sid_checks[before_sid].append((b_id, l_key))

        if wave_sid_checks:
            wave_sid_holders: list[tuple[int, str, SamsaraShiftRecordORM]] = []
            for sid_chunk in _chunked(list(wave_sid_checks.keys())):
                holder_rows = (
                    (
                        await session.execute(
                            select(SamsaraShiftRecordORM).where(
                                SamsaraShiftRecordORM.samsara_shift_id.in_(sid_chunk)
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for h_row in holder_rows:
                    h_sid = str(h_row.samsara_shift_id or "")
                    h_lkey = str(h_row.natural_shift_key)
                    for waiting_b_id, waiting_lkey in wave_sid_checks.get(h_sid, ()):
                        if h_lkey != waiting_lkey:
                            wave_sid_holders.append((waiting_b_id, h_sid, h_row))

            if wave_sid_holders:
                w_holder_batch_ids = sorted(
                    {
                        int(h_row.last_updated_batch_id)
                        for _, _, h_row in wave_sid_holders
                    }
                )
                w_holder_batches: dict[int, SamsaraImportBatchORM] = {}
                for b_chunk in _chunked(w_holder_batch_ids):
                    b_rows = (
                        (
                            await session.execute(
                                select(SamsaraImportBatchORM).where(
                                    SamsaraImportBatchORM.id.in_(b_chunk)
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    for b_row in b_rows:
                        w_holder_batches[int(b_row.id)] = b_row

                w_holder_chains = await _load_committed_revision_chains_for_keys(
                    session,
                    sorted(
                        {
                            str(h_row.natural_shift_key)
                            for _, _, h_row in wave_sid_holders
                        }
                    ),
                )

                for waiting_b_id, h_sid, h_row in wave_sid_holders:
                    h_batch_id = int(h_row.last_updated_batch_id)
                    if h_batch_id == waiting_b_id:
                        continue
                    h_batch = w_holder_batches.get(h_batch_id)
                    if (
                        h_batch is not None
                        and h_batch_id != valid_batch_id
                        and str(h_batch.status) == ImportBatchStatus.COMMITTED.value
                    ):
                        committed_at_by_batch.setdefault(
                            h_batch_id, coerce_db_utc_datetime(h_batch.committed_at)
                        )
                        edges[h_batch_id].add(waiting_b_id)
                        dependent_batches.add(h_batch_id)
                        if h_batch_id not in expanded_batches:
                            frontier.add(h_batch_id)
                        chain = _sid_holder_introduction_chain(
                            w_holder_chains.get(str(h_row.natural_shift_key), ()),
                            holder_sid=h_sid,
                            holder_version=int(h_row.version),
                            target_batch_id=waiting_b_id,
                        )
                        prev_chain_id = h_batch_id
                        for chain_b_id, chain_committed_at in chain:
                            if chain_b_id == valid_batch_id:
                                break
                            committed_at_by_batch.setdefault(
                                chain_b_id, chain_committed_at
                            )
                            edges[chain_b_id].add(waiting_b_id)
                            if chain_b_id != prev_chain_id:
                                edges[prev_chain_id].add(chain_b_id)
                            dependent_batches.add(chain_b_id)
                            if chain_b_id not in expanded_batches:
                                frontier.add(chain_b_id)
                            prev_chain_id = chain_b_id
                    else:
                        has_unresolvable_conflict = True

    # 7. Assemble exact ReversalConflictItem list and safe reversal order.
    conflict_items: list[ReversalConflictItem] = []

    for spec in pending_conflicts:
        if spec.has_invalid_before_json:
            has_unresolvable_conflict = True
        candidates = later_committed_by_key.get(spec.logical_shift_key, [])
        blocking_batch_id: int | None = None
        if candidates and spec.kind == "version_or_batch_mismatch":
            candidate_ids = {b_id for b_id, _ in candidates}
            if (
                spec.current_last_updated_batch_id is not None
                and spec.current_last_updated_batch_id in candidate_ids
            ):
                blocking_batch_id = spec.current_last_updated_batch_id
            else:
                blocking_batch_id = max(
                    candidates, key=lambda item: (item[1], item[0])
                )[0]

        if spec.kind == "missing_row":
            has_unresolvable_conflict = True
            reason = (
                "Target shift record is missing from samsara_shift_records "
                "(deleted out-of-band)."
            )
        elif spec.kind == "malformed_after":
            has_unresolvable_conflict = True
            reason = "Revision after-image snapshot is missing or malformed."
        elif spec.kind == "invalid_before":
            has_unresolvable_conflict = True
            reason = (
                "Update revision is missing a valid before-image snapshot required "
                "for safe restoration."
            )
        elif spec.kind == "snapshot_drift":
            has_unresolvable_conflict = True
            reason = (
                "Current shift record snapshot no longer matches batch after-image "
                "(out-of-band modification detected)."
            )
        elif spec.kind == "samsara_shift_id_collision":
            blocking_batch_id = spec.sid_collision_batch_id
            if blocking_batch_id is not None:
                reason = (
                    f"Restoring samsara_shift_id '{spec.sid_collision_value}' conflicts "
                    f"with another live shift owned by committed import batch "
                    f"id={blocking_batch_id}."
                )
            else:
                has_unresolvable_conflict = True
                reason = (
                    f"Restoring samsara_shift_id '{spec.sid_collision_value}' conflicts "
                    "with another live shift record outside a reversible committed batch."
                )
        else:
            # spec.kind == "version_or_batch_mismatch"
            if blocking_batch_id is not None:
                reason = (
                    f"Shift record was modified by later committed import batch "
                    f"id={blocking_batch_id} (expected version {spec.expected_version}, "
                    f"current version {spec.current_version})."
                )
            else:
                has_unresolvable_conflict = True
                reason = (
                    f"Current shift record version ({spec.current_version}) or "
                    f"owner batch ({spec.current_last_updated_batch_id}) does not match "
                    f"batch id={valid_batch_id} after-image version {spec.expected_version} "
                    "with no later committed batch found."
                )

        conflict_items.append(
            ReversalConflictItem(
                logical_shift_key=spec.logical_shift_key,
                shift_record_id=spec.shift_record_id,
                operation=spec.operation,
                expected_version=spec.expected_version,
                current_version=spec.current_version,
                blocking_batch_id=blocking_batch_id,
                reason=reason,
            )
        )

    blocking_batch_ids, computed_safe_order = _topological_safe_order(
        target_batch_id=valid_batch_id,
        dependent_batches=dependent_batches,
        edges=edges,
        committed_at_by_batch=committed_at_by_batch,
    )
    recommended_safe_order: tuple[int, ...] = (
        computed_safe_order
        if (
            not has_unresolvable_conflict
            and computed_safe_order is not None
            and bool(blocking_batch_ids)
        )
        else ()
    )

    return BatchReversalPlan(
        batch_id=valid_batch_id,
        batch_status=batch_status,
        is_already_rolled_back=False,
        can_reverse=False,
        revisions_to_delete_count=revisions_to_delete_count,
        revisions_to_restore_count=revisions_to_restore_count,
        affected_logical_shift_keys=affected_keys,
        conflicts=tuple(conflict_items),
        blocking_batch_ids=blocking_batch_ids,
        recommended_safe_order=recommended_safe_order,
    )


async def evaluate_batch_reversal_safety(
    batch_id: int,
    *,
    auth_context: AuthContext | None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> BatchReversalPlan:
    """Standalone read-only wrapper around `evaluate_batch_reversal_safety_in_session`.

    Enforces `require_explicit_manager(auth_context)` and `batch_id` validation BEFORE
    opening any database session or executing SQL.
    """
    ctx = require_explicit_manager(auth_context)
    valid_batch_id = _validate_positive_int(batch_id, "batch_id")

    async def _op(db: AsyncSession) -> BatchReversalPlan:
        return await evaluate_batch_reversal_safety_in_session(
            db,
            valid_batch_id,
            auth_context=ctx,
        )

    return await run_import_read_session(
        _op,
        session=session,
        session_factory=session_factory,
    )


def _validate_optional_snapshot_event_id(snapshot_event_id: str | None) -> str | None:
    """Validates optional `snapshot_event_id` BEFORE ANY SQL executes."""
    if snapshot_event_id is None:
        return None
    if not isinstance(snapshot_event_id, str):
        raise TypeError(
            "snapshot_event_id must be a str or None, "
            f"got {type(snapshot_event_id).__name__}."
        )
    cleaned = snapshot_event_id.strip()
    if not cleaned:
        raise ValueError("snapshot_event_id must be non-empty when provided.")
    if len(cleaned) > MAX_EVENT_ID_LEN:
        raise ValueError(
            f"snapshot_event_id must be at most {MAX_EVENT_ID_LEN} characters, "
            f"got {len(cleaned)}."
        )
    return cleaned


def _validate_optional_as_of_date(as_of_date: date | None) -> date | None:
    if as_of_date is None:
        return None
    if not isinstance(as_of_date, date) or isinstance(as_of_date, datetime):
        raise TypeError(
            f"as_of_date must be datetime.date or None, got {type(as_of_date).__name__}."
        )
    return as_of_date


@dataclass(frozen=True)
class BatchReversalResult:
    """Immutable result of reversing a committed Samsara CSV import batch (`D-014i`, Row 27b)."""

    reversed: bool
    committed: bool
    is_already_rolled_back: bool
    batch_id: int
    batch_status: str
    actor: str
    rolled_back_at_utc: datetime | None
    deleted_shift_ids: tuple[int, ...] = ()
    restored_shift_ids: tuple[int, ...] = ()
    unlinked_exception_count: int = 0
    plan: BatchReversalPlan | None = None
    ranking_snapshot: RankingSnapshotDTO | None = None
    cache_epoch: int | None = None


async def reverse_samsara_import_batch_in_session(
    session: AsyncSession,
    batch_id: int,
    *,
    auth_context: AuthContext | None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    snapshot_event_id: str | None = None,
) -> BatchReversalResult:
    """Executes D-008 guarded batch reversal inside a caller-owned session (flush only).

    - Enforces `require_explicit_manager(auth_context)` and input checks BEFORE ANY SQL.
    - Acquires `_acquire_d008_system_lock(session)`, locks the target batch row via
      `.with_for_update()`, and re-evaluates `evaluate_batch_reversal_safety_in_session`
      inside the SAME locked transaction.
    - Returns idempotently with 0 DB writes and `ranking_snapshot=None` if already rolled back.
    - Raises `BatchReversalConflictError(plan=plan)` with 0 DB writes if unsafe.
    - Reverses ONLY owned inserts/updates, marks batch `rolled_back`, and appends ONE
      `CAUSE_SAMSARA_REVERSAL` ranking snapshot inside the same transaction.
    - NEVER commits on its own (`committed=False`, `cache_epoch=None`).
    """
    # 1. Fail-closed RBAC & strict input validation BEFORE ANY SQL.
    ctx = require_explicit_manager(auth_context)
    valid_batch_id = _validate_positive_int(batch_id, "batch_id")
    resolved_as_of = _validate_optional_as_of_date(as_of_date)
    cleaned_event_id = _validate_optional_snapshot_event_id(snapshot_event_id)
    actor = format_manager_actor(ctx)

    # 2. Acquire canonical D-008 outer lock BEFORE locking batch row & re-evaluating safety.
    await _acquire_d008_system_lock(session)

    batch_row = (
        (
            await session.execute(
                select(SamsaraImportBatchORM)
                .where(SamsaraImportBatchORM.id == valid_batch_id)
                .with_for_update()
            )
        )
        .scalars()
        .first()
    )
    if batch_row is None:
        raise BatchReversalNotFoundError(
            f"Samsara import batch id={valid_batch_id} was not found.",
            batch_id=valid_batch_id,
        )

    # 3. Authoritative reversal safety check inside the SAME locked session.
    plan = await evaluate_batch_reversal_safety_in_session(
        session,
        valid_batch_id,
        auth_context=ctx,
    )

    # 4. Idempotent repeat undo -> 0 DB writes, 0 snapshots.
    if plan.is_already_rolled_back:
        return BatchReversalResult(
            reversed=False,
            committed=False,
            is_already_rolled_back=True,
            batch_id=valid_batch_id,
            batch_status=plan.batch_status,
            actor=actor,
            rolled_back_at_utc=coerce_db_utc_datetime(batch_row.rolled_back_at),
            deleted_shift_ids=(),
            restored_shift_ids=(),
            unlinked_exception_count=0,
            plan=plan,
            ranking_snapshot=None,
            cache_epoch=None,
        )

    # 5. Refuse conflicting reversals atomically with 0 DB writes.
    if not plan.can_reverse:
        raise BatchReversalConflictError(
            f"Cannot safely reverse Samsara import batch id={valid_batch_id}: "
            f"{len(plan.conflicts)} conflict(s) detected.",
            plan=plan,
        )

    # 6. Load batch revisions in reverse order and reverse ONLY owned shift mutations.
    revisions = (
        (
            await session.execute(
                select(SamsaraShiftRevisionORM)
                .where(SamsaraShiftRevisionORM.batch_id == valid_batch_id)
                .order_by(
                    SamsaraShiftRevisionORM.sequence_no.desc(),
                    SamsaraShiftRevisionORM.id.desc(),
                )
            )
        )
        .scalars()
        .all()
    )

    shift_reversals = await apply_batch_shift_reversals_in_session(
        session,
        batch_id=valid_batch_id,
        revisions=revisions,
        auth_context=ctx,
    )

    # 7. Mark batch rolled_back (excludes summaries & frees digest/window for re-import).
    rolled_back_at_utc = datetime.now(UTC)
    rb_batch = await mark_import_batch_rolled_back_in_session(
        session,
        batch_id=valid_batch_id,
        rolled_back_at_utc=rolled_back_at_utc,
        auth_context=ctx,
    )

    # 8. Append ONE immutable CAUSE_SAMSARA_REVERSAL ranking snapshot inside SAME transaction.
    resolved_event_id = (
        cleaned_event_id
        if cleaned_event_id is not None
        else f"{CAUSE_SAMSARA_REVERSAL}:batch:{valid_batch_id}"
    )
    ranking_snapshot = await append_ranking_snapshot_in_session(
        session,
        cause=CAUSE_SAMSARA_REVERSAL,
        auth_context=ctx,
        drivers=drivers,
        as_of_date=resolved_as_of,
        event_id=resolved_event_id,
        import_batch_id=valid_batch_id,
        input_summary_extra={
            "reversed_batch_id": valid_batch_id,
            "deleted_shift_count": len(shift_reversals.deleted_shift_ids),
            "restored_shift_count": len(shift_reversals.restored_shift_ids),
            "unlinked_exception_count": shift_reversals.unlinked_exception_count,
        },
    )

    return BatchReversalResult(
        reversed=True,
        committed=False,
        is_already_rolled_back=False,
        batch_id=valid_batch_id,
        batch_status=rb_batch.status,
        actor=rb_batch.rolled_back_by,
        rolled_back_at_utc=rb_batch.rolled_back_at_utc,
        deleted_shift_ids=shift_reversals.deleted_shift_ids,
        restored_shift_ids=shift_reversals.restored_shift_ids,
        unlinked_exception_count=shift_reversals.unlinked_exception_count,
        plan=plan,
        ranking_snapshot=ranking_snapshot,
        cache_epoch=None,
    )


async def reverse_samsara_import_batch(
    batch_id: int,
    *,
    auth_context: AuthContext | None,
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    snapshot_event_id: str | None = None,
    session_factory: SessionFactory | None = None,
    on_reversal_success: Callable[[BatchReversalResult], None] | None = None,
) -> BatchReversalResult:
    """Atomically reverses a committed Samsara import batch with post-commit invalidation.

    - Enforces `require_explicit_manager(auth_context)` and input checks BEFORE opening
      any database session or executing SQL.
    - Executes `reverse_samsara_import_batch_in_session` inside ONE transaction under
      the D-008 outer lock and commits ONCE.
    - On already-rolled-back batches, rolls back cleanly with 0 writes, 0 snapshots,
      no cache epoch bump, and no `on_reversal_success` callback.
    - On any conflict, validation, DB, or snapshot failure, rolls back the entire
      transaction and leaves cache epoch & `on_reversal_success` untouched.
    - Increments `get_samsara_import_cache_epoch()` and invokes `on_reversal_success`
      STRICTLY AFTER `commit()` succeeds.
    """
    ctx = require_explicit_manager(auth_context)
    valid_batch_id = _validate_positive_int(batch_id, "batch_id")
    resolved_as_of = _validate_optional_as_of_date(as_of_date)
    cleaned_event_id = _validate_optional_snapshot_event_id(snapshot_event_id)
    if on_reversal_success is not None and not callable(on_reversal_success):
        raise TypeError(
            "on_reversal_success must be callable or None, "
            f"got {type(on_reversal_success).__name__}."
        )

    async def _run_in_db(db: AsyncSession) -> BatchReversalResult:
        try:
            staged_result = await reverse_samsara_import_batch_in_session(
                db,
                valid_batch_id,
                auth_context=ctx,
                drivers=drivers,
                as_of_date=resolved_as_of,
                snapshot_event_id=cleaned_event_id,
            )
            if staged_result.is_already_rolled_back:
                await db.rollback()
                return staged_result
            await db.commit()
            return staged_result
        except BaseException:
            await db.rollback()
            raise

    if session_factory is not None:
        async with session_factory() as db:
            tx_result = await _run_in_db(db)
    else:
        await init_db()
        async with get_db_session() as db:
            tx_result = await _run_in_db(db)

    if tx_result.is_already_rolled_back:
        return replace(
            tx_result,
            reversed=False,
            committed=False,
            cache_epoch=get_samsara_import_cache_epoch(),
        )

    # Strictly post-commit: DB transaction is now durably committed.
    new_epoch = _bump_samsara_import_cache_epoch()
    final_result = replace(
        tx_result,
        reversed=True,
        committed=True,
        cache_epoch=new_epoch,
    )
    if on_reversal_success is not None:
        on_reversal_success(final_result)
    return final_result
