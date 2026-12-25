"""Manager-only Samsara import batch history & safe batch reversal view (`src/ui/samsara_import_history.py`, Row 33c).

Enforces fail-closed server-side `require_explicit_manager(auth_context)` before
any DB query or UI render, loads durable committed and rolled-back batch history
fresh from PostgreSQL/SQLite via `src/performance_service.py:list_import_batches`,
evaluates per-batch reversal safety via `src/samsara_reversal.py:evaluate_batch_reversal_safety`,
blocks conflicting reversals with clear dependency ordering (`recommended_safe_order`),
requires deliberate confirmation before executing `reverse_samsara_import_batch`,
uses pre-widget reset flags (never mutating or deleting an instantiated widget key),
disables Undo when `db_read_error=True`, and sanitizes all DB errors.

Owns `samsara_history_*` and `samsara_undo_*` widget/session keys exclusively.
Zero `sqlalchemy`, `src.database`, `src.samsara_import_store`, or
`src.performance_store` imports.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from types import MappingProxyType
from typing import Any, cast

import pandas as pd
import streamlit as st

from src.auth import AuthContext, AuthorizationError, require_explicit_manager
from src.history_store import run_async
from src.performance_service import (
    SamsaraImportBatchSummaryDTO,
    SessionFactory,
    list_import_batches,
)
from src.samsara_csv import sanitize_upload_filename
from src.samsara_reversal import (
    BatchReversalConflictError,
    BatchReversalError,
    BatchReversalPlan,
    BatchReversalResult,
    evaluate_batch_reversal_safety,
    reverse_samsara_import_batch,
)

logger = logging.getLogger(__name__)

SAMSARA_UNDO_CONFIRM_PREFIX: str = "samsara_undo_confirm_"
SAMSARA_UNDO_BUTTON_PREFIX: str = "samsara_undo_btn_"
SAMSARA_UNDO_PENDING_RESET_KEY: str = "samsara_undo_pending_reset"
SAMSARA_LAST_REVERSAL_SUMMARY_KEY: str = "samsara_last_reversal_summary"
SAMSARA_LAST_REVERSAL_ERROR_KEY: str = "samsara_last_reversal_error"

BATCH_STATUS_LABELS: dict[str, str] = {
    "committed": "Committed",
    "rolled_back": "Rolled Back",
    "preview": "Preview",
}


@dataclass(frozen=True)
class ImportBatchHistoryRow:
    """Sanitized display model for one durable Samsara import batch history row."""

    batch_id: int
    status: str
    status_label: str
    window_label: str
    source_basenames: tuple[str, ...]
    basenames_label: str
    inserted_shift_count: int
    updated_shift_count: int
    unchanged_shift_count: int
    skipped_shift_count: int
    preview_digest_short: str
    actor: str
    committed_at_label: str
    rolled_back_by: str
    rolled_back_at_label: str
    reversal_plan: BatchReversalPlan | None
    can_reverse: bool
    reversal_status_label: str
    recommended_safe_order_label: str
    conflict_reasons: tuple[str, ...]


@dataclass(frozen=True)
class SamsaraImportHistoryResult:
    """Result returned by `render_samsara_import_history` (Row 33c)."""

    batches: tuple[SamsaraImportBatchSummaryDTO, ...]
    rows: tuple[ImportBatchHistoryRow, ...]
    reversal_plans_by_batch_id: Mapping[int, BatchReversalPlan]
    reversal_result: BatchReversalResult | None = None
    reversal_error: str | None = None
    blocked_conflict_plan: BatchReversalPlan | None = None


def format_batch_status(status: str) -> str:
    """Formats a batch status string into its display label."""
    return BATCH_STATUS_LABELS.get(status.strip().lower(), status.strip().title())


def format_recommended_safe_order(order: Sequence[int]) -> str:
    """Formats a safe reversal dependency sequence (e.g. `(2, 1)` -> `Undo Batch #2 before Batch #1`)."""
    if not order:
        return "—"
    if len(order) == 1:
        return f"Undo Batch #{order[0]}"
    return "Undo " + " before ".join(f"Batch #{bid}" for bid in order)


def _format_utc_timestamp(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def load_import_batch_history(
    *,
    auth_context: AuthContext | None,
    status: str | None = None,
    limit: int = 50,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> tuple[SamsaraImportBatchSummaryDTO, ...]:
    """Loads durable sanitized import batch history via `src.performance_service.list_import_batches`.

    Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
    """
    ctx = require_explicit_manager(auth_context)
    runner = async_runner if async_runner is not None else run_async
    batches: tuple[SamsaraImportBatchSummaryDTO, ...] = runner(
        list_import_batches(
            status=status,
            limit=limit,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )
    return batches


def load_batch_reversal_plans(
    batches: Sequence[SamsaraImportBatchSummaryDTO],
    *,
    auth_context: AuthContext | None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> dict[int, BatchReversalPlan]:
    """Evaluates read-only reversal safety for every committed batch in `batches`.

    Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
    """
    ctx = require_explicit_manager(auth_context)
    committed_ids = [b.batch_id for b in batches if b.status == "committed"]
    if not committed_ids:
        return {}

    async def _evaluate_all() -> dict[int, BatchReversalPlan]:
        plans: dict[int, BatchReversalPlan] = {}
        for bid in committed_ids:
            plans[bid] = await evaluate_batch_reversal_safety(
                bid,
                auth_context=ctx,
                session_factory=session_factory,
            )
        return plans

    runner = async_runner if async_runner is not None else run_async
    result: dict[int, BatchReversalPlan] = runner(_evaluate_all())
    return result


def submit_batch_reversal(
    batch_id: int,
    *,
    auth_context: AuthContext | None,
    as_of_date: date | None = None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
    on_reversal_success: Callable[[BatchReversalResult], None] | None = None,
    db_degraded: bool = False,
) -> BatchReversalResult:
    """Executes atomic batch reversal via `src.samsara_reversal.reverse_samsara_import_batch`.

    Enforces `require_explicit_manager(auth_context)` and degraded-DB refusal BEFORE ANY SQL.
    """
    ctx = require_explicit_manager(auth_context)
    if db_degraded:
        raise RuntimeError(
            "Database connection is currently degraded; Samsara batch reversal is disabled."
        )
    runner = async_runner if async_runner is not None else run_async
    result: BatchReversalResult = runner(
        reverse_samsara_import_batch(
            batch_id,
            auth_context=ctx,
            as_of_date=as_of_date,
            session_factory=session_factory,
            on_reversal_success=on_reversal_success,
        )
    )
    return result


def build_import_batch_history_rows(
    batches: Sequence[SamsaraImportBatchSummaryDTO],
    plans_by_batch_id: Mapping[int, BatchReversalPlan],
) -> tuple[ImportBatchHistoryRow, ...]:
    """Builds pure sanitized display rows for durable import batch history."""
    rows: list[ImportBatchHistoryRow] = []
    for batch in batches:
        safe_names = tuple(sanitize_upload_filename(n) for n in batch.source_basenames)
        plan = plans_by_batch_id.get(batch.batch_id)
        if batch.status == "rolled_back":
            can_reverse = False
            reversal_status = "Rolled Back"
            safe_order_label = "—"
            conflict_reasons: tuple[str, ...] = ()
        elif plan is not None:
            can_reverse = plan.can_reverse
            if plan.can_reverse:
                reversal_status = "Safe to Undo"
                safe_order_label = f"Undo Batch #{batch.batch_id}"
                conflict_reasons = ()
            else:
                reversal_status = "Blocked (Conflict)"
                safe_order_label = format_recommended_safe_order(
                    plan.recommended_safe_order
                )
                conflict_reasons = tuple(c.reason for c in plan.conflicts)
        else:
            can_reverse = False
            reversal_status = "Unavailable"
            safe_order_label = "—"
            conflict_reasons = ()

        digest_short = (
            f"{batch.preview_digest[:12]}…"
            if len(batch.preview_digest) > 12
            else batch.preview_digest
        )
        rows.append(
            ImportBatchHistoryRow(
                batch_id=batch.batch_id,
                status=batch.status,
                status_label=format_batch_status(batch.status),
                window_label=(
                    f"{batch.window.start_date.isoformat()} to "
                    f"{batch.window.end_date.isoformat()}"
                ),
                source_basenames=safe_names,
                basenames_label=", ".join(safe_names) if safe_names else "—",
                inserted_shift_count=batch.inserted_shift_count,
                updated_shift_count=batch.updated_shift_count,
                unchanged_shift_count=batch.unchanged_shift_count,
                skipped_shift_count=batch.skipped_shift_count,
                preview_digest_short=digest_short,
                actor=batch.actor,
                committed_at_label=_format_utc_timestamp(batch.committed_at_utc),
                rolled_back_by=batch.rolled_back_by or "—",
                rolled_back_at_label=_format_utc_timestamp(batch.rolled_back_at_utc),
                reversal_plan=plan,
                can_reverse=can_reverse,
                reversal_status_label=reversal_status,
                recommended_safe_order_label=safe_order_label,
                conflict_reasons=conflict_reasons,
            )
        )
    return tuple(rows)


def build_import_batch_history_df(
    rows: Sequence[ImportBatchHistoryRow],
) -> pd.DataFrame:
    """Builds the durable import batch history DataFrame."""
    records = [
        {
            "Batch #": r.batch_id,
            "Status": r.status_label,
            "Window (PT)": r.window_label,
            "Files": r.basenames_label,
            "Inserted": r.inserted_shift_count,
            "Updated": r.updated_shift_count,
            "Unchanged": r.unchanged_shift_count,
            "Skipped": r.skipped_shift_count,
            "Review Digest": r.preview_digest_short,
            "Actor": r.actor,
            "Committed At": r.committed_at_label,
            "Rolled Back By": r.rolled_back_by,
            "Rolled Back At": r.rolled_back_at_label,
            "Undo Safety": r.reversal_status_label,
            "Safe Order": r.recommended_safe_order_label,
        }
        for r in rows
    ]
    return pd.DataFrame(
        records,
        columns=[
            "Batch #",
            "Status",
            "Window (PT)",
            "Files",
            "Inserted",
            "Updated",
            "Unchanged",
            "Skipped",
            "Review Digest",
            "Actor",
            "Committed At",
            "Rolled Back By",
            "Rolled Back At",
            "Undo Safety",
            "Safe Order",
        ],
    )


def _build_sanitized_reversal_summary(
    result: BatchReversalResult,
) -> dict[str, Any]:
    return {
        "batch_id": result.batch_id,
        "batch_status": result.batch_status,
        "reversed": result.reversed,
        "committed": result.committed,
        "actor": result.actor,
        "deleted_shift_count": len(result.deleted_shift_ids),
        "restored_shift_count": len(result.restored_shift_ids),
        "unlinked_exception_count": result.unlinked_exception_count,
        "ranking_snapshot_id": (
            result.ranking_snapshot.snapshot_id
            if result.ranking_snapshot is not None
            else None
        ),
        "rolled_back_at_utc": (
            result.rolled_back_at_utc.isoformat()
            if result.rolled_back_at_utc is not None
            else None
        ),
    }


def _schedule_undo_checkbox_reset(
    session_map: MutableMapping[str, Any],
    batch_id: int,
) -> None:
    """Queues pre-widget reset for `samsara_undo_confirm_{batch_id}` on next rerun."""
    existing = session_map.get(SAMSARA_UNDO_PENDING_RESET_KEY)
    pending: list[int] = (
        [int(x) for x in existing if isinstance(x, int)]
        if isinstance(existing, list)
        else []
    )
    if batch_id not in pending:
        pending.append(batch_id)
    session_map[SAMSARA_UNDO_PENDING_RESET_KEY] = pending


def render_samsara_import_history(
    *,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    as_of_date: date | None = None,
    limit: int = 50,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> SamsaraImportHistoryResult | None:
    """Renders durable Samsara import batch history & safe reversal controls (Row 33c)."""
    try:
        ctx = require_explicit_manager(auth_context)
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to view Samsara Import History."
        )
        return None

    db_degraded = bool(st.session_state.get("db_read_error", False))
    if db_degraded:
        st.warning(
            "Database connection is currently degraded. Samsara import batch "
            "history and undo controls are temporarily unavailable."
        )
        return None

    try:
        batches = load_import_batch_history(
            auth_context=ctx,
            limit=limit,
            session_factory=session_factory,
            async_runner=async_runner,
        )
        plans = load_batch_reversal_plans(
            batches,
            auth_context=ctx,
            session_factory=session_factory,
            async_runner=async_runner,
        )
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to view Samsara Import History."
        )
        return None
    except Exception:
        logger.exception("Failed to load Samsara import batch history.")
        st.warning(
            "Unable to load Samsara import batch history right now. "
            "Please try again shortly."
        )
        return None

    rows = build_import_batch_history_rows(batches, plans)
    session_map = cast(MutableMapping[str, Any], st.session_state)

    st.divider()
    st.subheader("📜 Import Batch History & Reversal")
    if not rows:
        st.info("No Samsara import batches have been recorded yet.")
        return SamsaraImportHistoryResult(
            batches=batches,
            rows=(),
            reversal_plans_by_batch_id=MappingProxyType(plans),
        )

    st.dataframe(
        build_import_batch_history_df(rows),
        width="stretch",
        hide_index=True,
    )

    # Consume pending pre-widget resets strictly BEFORE instantiating any undo checkbox!
    raw_pending = session_map.pop(SAMSARA_UNDO_PENDING_RESET_KEY, None)
    if isinstance(raw_pending, list):
        for reset_bid in raw_pending:
            if isinstance(reset_bid, int):
                session_map[f"{SAMSARA_UNDO_CONFIRM_PREFIX}{reset_bid}"] = False

    committed_rows = [r for r in rows if r.status == "committed"]
    reversal_result: BatchReversalResult | None = None
    reversal_error: str | None = None
    blocked_conflict_plan: BatchReversalPlan | None = None

    if committed_rows:
        st.markdown("### ↩️ Undo Committed Batches")
        st.caption(
            "Undoing a batch reverses only that batch's shift inserts and updates. "
            "Manual performance exceptions, coaching records, driver mappings, and "
            "prior ranking snapshots are preserved."
        )

    for row in committed_rows:
        plan = row.reversal_plan
        btn_key = f"{SAMSARA_UNDO_BUTTON_PREFIX}{row.batch_id}"
        if plan is None or not row.can_reverse:
            st.markdown(
                f"**Batch #{row.batch_id}** ({row.window_label}) — "
                f"⛔ **{row.reversal_status_label}**"
            )
            if row.recommended_safe_order_label != "—":
                st.warning(
                    f"Cannot undo Batch #{row.batch_id} directly due to newer "
                    f"dependent batch edits. Recommended safe order: "
                    f"**{row.recommended_safe_order_label}**."
                )
            elif row.conflict_reasons:
                st.warning(
                    f"Cannot undo Batch #{row.batch_id}: {row.conflict_reasons[0]}"
                )
            st.button(
                f"↩️ Undo Batch #{row.batch_id}",
                key=btn_key,
                disabled=True,
            )
            continue

        confirm_key = f"{SAMSARA_UNDO_CONFIRM_PREFIX}{row.batch_id}"
        st.markdown(
            f"**Batch #{row.batch_id}** ({row.window_label}) — "
            f"✅ **{row.reversal_status_label}** "
            f"(deletes {plan.revisions_to_delete_count} insert(s), "
            f"restores {plan.revisions_to_restore_count} update(s))"
        )
        confirmed = bool(
            st.checkbox(
                f"I confirm undoing Batch #{row.batch_id} (manual exceptions, "
                "coaching records, and mappings will be preserved).",
                value=False,
                key=confirm_key,
                disabled=db_degraded,
            )
        )
        undo_clicked = bool(
            st.button(
                f"↩️ Undo Batch #{row.batch_id}",
                key=btn_key,
                disabled=db_degraded or not confirmed,
            )
        )
        if undo_clicked and confirmed and not db_degraded:
            # NEVER mutate/delete `confirm_key` post-widget; schedule pre-widget reset!
            _schedule_undo_checkbox_reset(session_map, row.batch_id)
            session_map["samsara_pending_ack_reset"] = True
            try:
                reversal_result = submit_batch_reversal(
                    row.batch_id,
                    auth_context=ctx,
                    as_of_date=as_of_date,
                    session_factory=session_factory,
                    async_runner=async_runner,
                    db_degraded=db_degraded,
                )
            except AuthorizationError:
                st.error(
                    "Dispatch Manager authorization is required to reverse Samsara import batches."
                )
                return None
            except BatchReversalConflictError as conflict_err:
                blocked_conflict_plan = conflict_err.plan
                safe_order_txt = format_recommended_safe_order(
                    conflict_err.plan.recommended_safe_order
                )
                reversal_error = (
                    f"Batch #{row.batch_id} cannot be reversed safely due to "
                    f"conflicting later edits. Recommended safe order: {safe_order_txt}."
                )
                session_map[SAMSARA_LAST_REVERSAL_ERROR_KEY] = reversal_error
                st.warning(reversal_error)
            except BatchReversalError:
                reversal_error = (
                    f"Unable to reverse Batch #{row.batch_id}. Refresh history "
                    "and verify batch status before retrying."
                )
                session_map[SAMSARA_LAST_REVERSAL_ERROR_KEY] = reversal_error
                st.error(reversal_error)
            except Exception:
                logger.exception("Failed to reverse Samsara import batch.")
                reversal_error = (
                    "Unable to reverse Samsara import batch right now. No changes "
                    "were saved; please retry shortly."
                )
                session_map[SAMSARA_LAST_REVERSAL_ERROR_KEY] = reversal_error
                st.error(reversal_error)
            else:
                if reversal_result.reversed:
                    session_map[SAMSARA_LAST_REVERSAL_SUMMARY_KEY] = (
                        _build_sanitized_reversal_summary(reversal_result)
                    )
                    session_map.pop(SAMSARA_LAST_REVERSAL_ERROR_KEY, None)
                    session_map.pop("samsara_committed_fingerprint", None)
                    snap_txt = (
                        f" · Ranking Snapshot #{reversal_result.ranking_snapshot.snapshot_id}"
                        if reversal_result.ranking_snapshot is not None
                        and reversal_result.ranking_snapshot.snapshot_id is not None
                        else ""
                    )
                    st.success(
                        f"Reversed Samsara Import Batch #{reversal_result.batch_id} "
                        f"({len(reversal_result.deleted_shift_ids)} inserted shift(s) removed, "
                        f"{len(reversal_result.restored_shift_ids)} updated shift(s) restored; "
                        f"manual exceptions, coaching, and mappings preserved{snap_txt})."
                    )
                    try:
                        batches = load_import_batch_history(
                            auth_context=ctx,
                            limit=limit,
                            session_factory=session_factory,
                            async_runner=async_runner,
                        )
                        plans = load_batch_reversal_plans(
                            batches,
                            auth_context=ctx,
                            session_factory=session_factory,
                            async_runner=async_runner,
                        )
                        rows = build_import_batch_history_rows(batches, plans)
                    except Exception:
                        logger.exception(
                            "Reversed batch succeeded, but failed to refresh batch history."
                        )
                elif reversal_result.is_already_rolled_back:
                    st.info(
                        f"Batch #{reversal_result.batch_id} was already rolled back."
                    )

    return SamsaraImportHistoryResult(
        batches=batches,
        rows=rows,
        reversal_plans_by_batch_id=MappingProxyType(plans),
        reversal_result=reversal_result,
        reversal_error=reversal_error,
        blocked_conflict_plan=blocked_conflict_plan,
    )


__all__ = [
    "BATCH_STATUS_LABELS",
    "SAMSARA_LAST_REVERSAL_ERROR_KEY",
    "SAMSARA_LAST_REVERSAL_SUMMARY_KEY",
    "SAMSARA_UNDO_BUTTON_PREFIX",
    "SAMSARA_UNDO_CONFIRM_PREFIX",
    "SAMSARA_UNDO_PENDING_RESET_KEY",
    "ImportBatchHistoryRow",
    "SamsaraImportHistoryResult",
    "build_import_batch_history_df",
    "build_import_batch_history_rows",
    "format_batch_status",
    "format_recommended_safe_order",
    "load_batch_reversal_plans",
    "load_import_batch_history",
    "render_samsara_import_history",
    "run_async",
    "submit_batch_reversal",
]
