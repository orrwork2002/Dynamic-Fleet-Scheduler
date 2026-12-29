"""D-008 guarded Samsara import commit orchestration & atomic transaction service (Task 26).

Implements the complete server-side authorized, D-008-locked, atomic Samsara import commit
pipeline (`D-008`, `D-014h`, `D-014i`):
- Enforces `require_explicit_manager(auth_context)` and input validation BEFORE ANY SQL.
- Acquires the canonical D-008 outer lock (`_acquire_d008_system_lock` on
  `SystemConstraintParamsORM(1)`) BEFORE rebuilding the fresh preview in the SAME
  session via `build_samsara_import_preview_in_session`.
- Compares server-recomputed `preview_fingerprint` in constant time (`hmac.compare_digest`),
  raising `SamsaraImportStalePreviewError` with `fresh_preview` on any mismatch.
- Strictly blocks ANY `red_count > 0` upload (`SamsaraImportBlockedError`), even if
  `explicitly_acknowledged=True` and every issue ID is forged.
- Enforces exact-set explicit acknowledgement for `yellow_count > 0`
  (`SamsaraImportAcknowledgementRequiredError`), without ever validating mismatched
  CSV 1 summaries or fabricating missing speed-tracked denominators.
- Allows GREEN/BLUE-only uploads cleanly with `explicitly_acknowledged=False` and
  `acknowledged_yellow_issue_ids=()`.
- Treats exact duplicate `(content_set_digest, window)` and all-unchanged uploads as strict
  no-ops (0 batches, 0 shifts, 0 revisions, 0 summaries, 0 ranking snapshots, and NO
  post-commit cache invalidation).
- Commits staged provenance, archived drivers, mappings, shift inserts/updates, immutable
  revisions, CSV 1 / CSV 3 summaries, finalized batch status/acknowledgements, and a single
  canonical `CAUSE_SAMSARA_IMPORT` ranking snapshot (`append_ranking_snapshot_in_session`)
  atomically inside ONE transaction, invalidating cached views (`get_samsara_import_cache_epoch`
  and optional `on_commit_success` hook) STRICTLY AFTER `commit()` succeeds.

Zero `streamlit` imports.
"""

from __future__ import annotations

import hmac
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from types import MappingProxyType

from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import AuthContext, format_manager_actor, require_explicit_manager
from src.database import get_db_session, init_db
from src.models import DriverProfile
from src.performance_engine import compute_covered_row_fingerprint
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    IdentityDecision,
    ImportPreviewResult,
    RankingSnapshotDTO,
    SamsaraDriverSummaryDTO,
    SamsaraShiftRecordDTO,
    SummaryValidationResult,
)
from src.ranking_history_store import (
    CAUSE_SAMSARA_IMPORT,
    MAX_EVENT_ID_LEN,
    append_ranking_snapshot_in_session,
)
from src.ranking_store import _acquire_d008_system_lock
from src.samsara_csv import (
    CsvImportLimits,
    RawCsvUpload,
    ShiftMatchDecision,
    compute_natural_shift_key,
    sanitize_upload_filename,
)
from src.samsara_import_store import (
    SessionFactory,
    finalize_import_batch_in_session,
    find_active_committed_batch_by_digest_in_session,
    plan_identity_decision_writes_in_session,
    stage_identity_write_plan_in_session,
    stage_import_batch_row_in_session,
    stage_import_summaries_in_session,
    stage_shift_records_and_revisions_in_session,
)
from src.samsara_preview import (
    ISSUE_CODE_SAMSARA_ON_ABSENCE,
    ISSUE_CODE_SCHEDULED_MISSING_SAMSARA,
    ReconciledImportProposal,
    SamsaraImportPreviewBundle,
    build_samsara_import_preview_in_session,
)
from src.scorecard_comparison import validate_reviewed_fingerprint

__all__ = [
    "GuardedImportCommitContext",
    "SamsaraImportAcknowledgement",
    "SamsaraImportAcknowledgementRequiredError",
    "SamsaraImportBlockedError",
    "SamsaraImportCommitError",
    "SamsaraImportCommitResult",
    "SamsaraImportStalePreviewError",
    "StagedBatchIdentityResult",
    "StagedShiftSummaryResult",
    "commit_samsara_import",
    "commit_samsara_import_in_session",
    "get_samsara_import_cache_epoch",
    "prepare_guarded_import_commit_in_session",
    "stage_import_batch_and_identities_in_session",
    "stage_shift_and_summary_writes_in_session",
]

_CACHE_EPOCH_LOCK = threading.Lock()
_SAMSARA_IMPORT_CACHE_EPOCH: int = 0


def get_samsara_import_cache_epoch() -> int:
    """Returns the monotonic cache epoch incremented STRICTLY AFTER committed imports."""
    with _CACHE_EPOCH_LOCK:
        return _SAMSARA_IMPORT_CACHE_EPOCH


def _bump_samsara_import_cache_epoch() -> int:
    with _CACHE_EPOCH_LOCK:
        global _SAMSARA_IMPORT_CACHE_EPOCH
        _SAMSARA_IMPORT_CACHE_EPOCH += 1
        return _SAMSARA_IMPORT_CACHE_EPOCH


_REQUIRED_ACK_RECORD_KEYS: frozenset[str] = frozenset(
    {
        "actor",
        "timestamp",
        "reviewed_digest",
        "acknowledged_issue_ids",
    }
)


def _require_import_preview(
    fresh_preview: ImportPreviewResult,
) -> ImportPreviewResult:
    if not isinstance(fresh_preview, ImportPreviewResult):
        raise TypeError(
            "fresh_preview must be an ImportPreviewResult, "
            f"got {type(fresh_preview).__name__}."
        )
    return fresh_preview


def _validate_explicitly_acknowledged(value: object) -> bool:
    if not isinstance(value, bool):
        raise TypeError(
            f"explicitly_acknowledged must be a bool, got {type(value).__name__}."
        )
    return value


def _clean_issue_id_items(
    raw_ids: Sequence[object],
    field_name: str,
) -> tuple[str, ...]:
    cleaned: list[str] = []
    for idx, item in enumerate(raw_ids):
        if not isinstance(item, str):
            raise TypeError(
                f"{field_name}[{idx}] must be a str, got {type(item).__name__}."
            )
        stripped = item.strip()
        if not stripped:
            raise ValueError(f"{field_name}[{idx}] must be a non-empty string.")
        cleaned.append(stripped)
    return tuple(dict.fromkeys(cleaned))


def _validate_yellow_issue_ids(raw_ids: object) -> tuple[str, ...]:
    if not isinstance(raw_ids, tuple):
        raise TypeError(
            "acknowledged_yellow_issue_ids must be a tuple of non-empty strings, "
            f"got {type(raw_ids).__name__}."
        )
    return _clean_issue_id_items(raw_ids, "acknowledged_yellow_issue_ids")


def _validate_required_issue_ids(raw_ids: Sequence[str]) -> tuple[str, ...]:
    if isinstance(raw_ids, (str, bytes, bytearray)):
        raise TypeError(
            "required_yellow_issue_ids must be a sequence of issue ID strings, "
            f"got {type(raw_ids).__name__}."
        )
    return _clean_issue_id_items(raw_ids, "required_yellow_issue_ids")


class SamsaraImportCommitError(ValueError):
    """Base domain error for Samsara import commit guard and transaction failures."""


class SamsaraImportBlockedError(SamsaraImportCommitError):
    """Raised when a Samsara import preview contains any RED blocking issue."""

    def __init__(
        self,
        reason: str,
        *,
        fresh_preview: ImportPreviewResult,
    ) -> None:
        validated_preview = _require_import_preview(fresh_preview)
        clean_reason = reason.strip() if isinstance(reason, str) else ""
        if not clean_reason:
            clean_reason = (
                "Samsara import is blocked by RED preview issue(s); "
                "resolve all red errors before committing."
            )
        super().__init__(clean_reason)
        self.reason: str = clean_reason
        self.fresh_preview: ImportPreviewResult = validated_preview


class SamsaraImportStalePreviewError(SamsaraImportCommitError):
    """Raised when the reviewed preview fingerprint does not match current locked state."""

    def __init__(
        self,
        reason: str,
        *,
        fresh_preview: ImportPreviewResult,
    ) -> None:
        validated_preview = _require_import_preview(fresh_preview)
        clean_reason = reason.strip() if isinstance(reason, str) else ""
        if not clean_reason:
            clean_reason = (
                "Reviewed Samsara import preview is stale or bound to another manager; "
                "re-review the refreshed preview before committing."
            )
        super().__init__(clean_reason)
        self.reason: str = clean_reason
        self.fresh_preview: ImportPreviewResult = validated_preview


class SamsaraImportAcknowledgementRequiredError(SamsaraImportCommitError):
    """Raised when YELLOW preview issues lack valid explicit acknowledgement."""

    def __init__(
        self,
        reason: str,
        *,
        fresh_preview: ImportPreviewResult,
        required_yellow_issue_ids: Sequence[str] | None = None,
    ) -> None:
        validated_preview = _require_import_preview(fresh_preview)
        required_ids = (
            validated_preview.yellow_issue_ids
            if required_yellow_issue_ids is None
            else _validate_required_issue_ids(required_yellow_issue_ids)
        )
        clean_reason = reason.strip() if isinstance(reason, str) else ""
        if not clean_reason:
            clean_reason = (
                "Explicit acknowledgement of every current YELLOW preview issue is "
                "required before committing."
            )
        super().__init__(clean_reason)
        self.reason: str = clean_reason
        self.fresh_preview: ImportPreviewResult = validated_preview
        self.required_yellow_issue_ids: tuple[str, ...] = required_ids


@dataclass(frozen=True)
class SamsaraImportAcknowledgement:
    """Manager-submitted consent payload bound to a reviewed import preview fingerprint."""

    reviewed_preview_fingerprint: str
    explicitly_acknowledged: bool = False
    acknowledged_yellow_issue_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        cleaned_fp = validate_reviewed_fingerprint(self.reviewed_preview_fingerprint)
        ack_flag = _validate_explicitly_acknowledged(self.explicitly_acknowledged)
        cleaned_ids = _validate_yellow_issue_ids(self.acknowledged_yellow_issue_ids)
        object.__setattr__(self, "reviewed_preview_fingerprint", cleaned_fp)
        object.__setattr__(self, "explicitly_acknowledged", ack_flag)
        object.__setattr__(self, "acknowledged_yellow_issue_ids", cleaned_ids)


@dataclass(frozen=True)
class GuardedImportCommitContext:
    """Validated, D-008-locked import commit entry context ready for Rows `26b`–`26d`."""

    actor: str
    preview_bundle: SamsaraImportPreviewBundle
    acknowledged_yellow_issue_ids: tuple[str, ...]
    yellow_acknowledgement_record: Mapping[str, object] | None
    checked_at_utc: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.actor, str) or not self.actor.strip():
            raise ValueError("actor must be a non-empty string.")
        if not isinstance(self.preview_bundle, SamsaraImportPreviewBundle):
            raise TypeError(
                "preview_bundle must be a SamsaraImportPreviewBundle, "
                f"got {type(self.preview_bundle).__name__}."
            )
        if self.preview_bundle.preview.red_count > 0:
            raise ValueError(
                "GuardedImportCommitContext cannot be constructed for a RED-blocked preview."
            )
        if not isinstance(self.checked_at_utc, datetime):
            raise TypeError(
                "checked_at_utc must be a timezone-aware datetime, "
                f"got {type(self.checked_at_utc).__name__}."
            )
        if (
            self.checked_at_utc.tzinfo is None
            or self.checked_at_utc.utcoffset() is None
        ):
            raise ValueError("checked_at_utc must be timezone-aware.")

        cleaned_ids = _validate_yellow_issue_ids(self.acknowledged_yellow_issue_ids)
        preview = self.preview_bundle.preview
        if preview.yellow_count > 0:
            if frozenset(cleaned_ids) != frozenset(preview.yellow_issue_ids):
                raise ValueError(
                    "acknowledged_yellow_issue_ids must match the preview's exact yellow issue set."
                )
            if not isinstance(self.yellow_acknowledgement_record, Mapping):
                raise ValueError(
                    "yellow_acknowledgement_record is required when yellow_count > 0."
                )
            missing_keys = _REQUIRED_ACK_RECORD_KEYS - set(
                self.yellow_acknowledgement_record.keys()
            )
            if missing_keys:
                raise ValueError(
                    "yellow_acknowledgement_record is missing required keys: "
                    f"{sorted(missing_keys)}."
                )
            record_copy = dict(self.yellow_acknowledgement_record)
            raw_rec_ids = record_copy.get("acknowledged_issue_ids")
            if isinstance(raw_rec_ids, Sequence) and not isinstance(
                raw_rec_ids, (str, bytes, bytearray)
            ):
                record_copy["acknowledged_issue_ids"] = _clean_issue_id_items(
                    raw_rec_ids,
                    "yellow_acknowledgement_record['acknowledged_issue_ids']",
                )
            frozen_record: Mapping[str, object] | None = MappingProxyType(record_copy)
        else:
            if cleaned_ids:
                raise ValueError(
                    "acknowledged_yellow_issue_ids must be empty when yellow_count == 0."
                )
            if self.yellow_acknowledgement_record is not None:
                raise ValueError(
                    "yellow_acknowledgement_record must be None when yellow_count == 0."
                )
            frozen_record = None

        object.__setattr__(self, "actor", self.actor.strip())
        object.__setattr__(self, "acknowledged_yellow_issue_ids", cleaned_ids)
        object.__setattr__(self, "yellow_acknowledgement_record", frozen_record)
        object.__setattr__(self, "checked_at_utc", self.checked_at_utc.astimezone(UTC))

    @property
    def preview(self) -> ImportPreviewResult:
        return self.preview_bundle.preview

    @property
    def reconciled(self) -> ReconciledImportProposal:
        return self.preview_bundle.reconciled

    @property
    def has_yellow_acknowledgement(self) -> bool:
        return self.yellow_acknowledgement_record is not None

    @property
    def is_noop(self) -> bool:
        return self.preview_bundle.reconciled.is_noop


def _validate_acknowledgement_input(
    acknowledgement: object,
) -> tuple[str, bool, tuple[str, ...]]:
    """Validates `acknowledgement` shape & fingerprint BEFORE ANY SQL executes."""
    if not isinstance(acknowledgement, SamsaraImportAcknowledgement):
        raise TypeError(
            "acknowledgement must be a SamsaraImportAcknowledgement, "
            f"got {type(acknowledgement).__name__}."
        )
    reviewed_fp = validate_reviewed_fingerprint(
        acknowledgement.reviewed_preview_fingerprint
    )
    explicitly_ack = _validate_explicitly_acknowledged(
        acknowledgement.explicitly_acknowledged
    )
    ack_yellow_ids = _validate_yellow_issue_ids(
        acknowledgement.acknowledged_yellow_issue_ids
    )
    return reviewed_fp, explicitly_ack, ack_yellow_ids


async def prepare_guarded_import_commit_in_session(
    session: AsyncSession,
    uploads: Sequence[RawCsvUpload],
    *,
    acknowledgement: SamsaraImportAcknowledgement,
    auth_context: AuthContext | None,
    selected_window: DateWindow | None = None,
    identity_decisions: Sequence[IdentityDecision] = (),
    shift_match_decisions: Sequence[ShiftMatchDecision] = (),
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    limits: CsvImportLimits | None = None,
    extra_aliases: Mapping[str, str] | None = None,
) -> GuardedImportCommitContext:
    """Enforces RBAC, D-008 lock, preview freshness, RED block, and YELLOW consent.

    Performs ZERO database writes: caller-owned staging (`26b`–`26c`) and atomic commit
    (`26d`) consume the returned `GuardedImportCommitContext` inside the same locked
    SQLAlchemy async transaction.
    """
    # 1. Fail-closed Dispatch Manager authorization BEFORE ANY SQL.
    ctx = require_explicit_manager(auth_context)

    # 2. Strict acknowledgement & fingerprint validation BEFORE ANY SQL.
    reviewed_fp, explicitly_ack, ack_yellow_ids = _validate_acknowledgement_input(
        acknowledgement
    )
    if as_of_date is not None and (
        not isinstance(as_of_date, date) or isinstance(as_of_date, datetime)
    ):
        raise TypeError(
            f"as_of_date must be datetime.date or None, got {type(as_of_date).__name__}."
        )

    # 3. Acquire canonical D-008 outer lock BEFORE reading/rebuilding the fresh preview.
    await _acquire_d008_system_lock(session)

    # 4. Rebuild authoritative read-only preview inside the SAME locked session.
    preview_bundle = await build_samsara_import_preview_in_session(
        session,
        uploads,
        auth_context=ctx,
        selected_window=selected_window,
        identity_decisions=identity_decisions,
        shift_match_decisions=shift_match_decisions,
        drivers=drivers,
        as_of_date=as_of_date,
        limits=limits,
        extra_aliases=extra_aliases,
    )
    fresh_preview = preview_bundle.preview

    # 5. Constant-time server-side preview fingerprint check (stale/cross-manager/tampered).
    if not hmac.compare_digest(reviewed_fp, fresh_preview.preview_fingerprint):
        raise SamsaraImportStalePreviewError(
            "Reviewed Samsara import preview fingerprint does not match the current "
            "manager, decisions, or locked database state; review the refreshed preview "
            "before committing.",
            fresh_preview=fresh_preview,
        )

    # 6. Strict RED blocking — NEVER allow commit when red_count > 0, even if acknowledged.
    if fresh_preview.red_count > 0:
        raise SamsaraImportBlockedError(
            f"Samsara import is blocked by {fresh_preview.red_count} RED issue(s); "
            "resolve all red errors and regenerate the preview before committing.",
            fresh_preview=fresh_preview,
        )

    # 7. Strict YELLOW explicit acknowledgement gate (exact issue-ID set equality).
    required_yellow_ids = fresh_preview.yellow_issue_ids
    if fresh_preview.yellow_count > 0:
        if not explicitly_ack:
            raise SamsaraImportAcknowledgementRequiredError(
                f"Explicit acknowledgement is required for {fresh_preview.yellow_count} "
                "YELLOW preview issue(s) before committing.",
                fresh_preview=fresh_preview,
                required_yellow_issue_ids=required_yellow_ids,
            )
        required_set = frozenset(required_yellow_ids)
        submitted_set = frozenset(ack_yellow_ids)
        if submitted_set != required_set:
            missing_count = len(required_set - submitted_set)
            unexpected_count = len(submitted_set - required_set)
            raise SamsaraImportAcknowledgementRequiredError(
                "Submitted yellow issue acknowledgements do not match the current "
                f"preview issue set (missing={missing_count}, "
                f"unexpected={unexpected_count}); explicitly acknowledge every current "
                "yellow issue.",
                fresh_preview=fresh_preview,
                required_yellow_issue_ids=required_yellow_ids,
            )
    elif ack_yellow_ids:
        raise SamsaraImportAcknowledgementRequiredError(
            "Unexpected yellow issue acknowledgement IDs submitted for a preview with "
            "zero yellow issues; submit against the current preview without forged IDs.",
            fresh_preview=fresh_preview,
            required_yellow_issue_ids=(),
        )

    # 8. Assemble immutable, sanitized GuardedImportCommitContext (zero DB writes).
    actor = format_manager_actor(ctx)
    checked_at_utc = datetime.now(UTC)
    if fresh_preview.yellow_count > 0:
        yellow_ack_record: Mapping[str, object] | None = MappingProxyType(
            {
                "actor": actor,
                "timestamp": checked_at_utc.isoformat(),
                "reviewed_digest": fresh_preview.preview_fingerprint,
                "acknowledged_issue_ids": required_yellow_ids,
            }
        )
        effective_ack_ids = required_yellow_ids
    else:
        yellow_ack_record = None
        effective_ack_ids = ()

    return GuardedImportCommitContext(
        actor=actor,
        preview_bundle=preview_bundle,
        acknowledged_yellow_issue_ids=effective_ack_ids,
        yellow_acknowledgement_record=yellow_ack_record,
        checked_at_utc=checked_at_utc,
    )


def _build_sanitized_reconciliation_payload(
    guarded_ctx: GuardedImportCommitContext,
) -> dict[str, object]:
    """Builds a strictly sanitized JSON-safe reconciliation summary (ZERO notes/addresses/PII)."""
    preview = guarded_ctx.preview
    reconciled = guarded_ctx.reconciled
    proposal = reconciled.proposal

    driver_val_counts: dict[str, int] = {}
    for item in preview.driver_validations:
        key = item.validation_result.value
        driver_val_counts[key] = driver_val_counts.get(key, 0) + 1

    hub_val_counts: dict[str, int] = {}
    for hub_item in preview.hub_summaries:
        key = hub_item.validation_result.value
        hub_val_counts[key] = hub_val_counts.get(key, 0) + 1

    driving_on_absence_count = sum(
        1 for issue in preview.issues if issue.code == ISSUE_CODE_SAMSARA_ON_ABSENCE
    )
    missing_samsara_count = sum(
        1
        for issue in preview.issues
        if issue.code == ISSUE_CODE_SCHEDULED_MISSING_SAMSARA
    )

    return {
        "rule_version": preview.rule_version,
        "file_kinds_present": [k.value for k in preview.file_kinds_present],
        "has_explicit_reporting_window": proposal.has_explicit_reporting_window,
        "red_count": preview.red_count,
        "yellow_count": preview.yellow_count,
        "green_blue_count": preview.green_blue_count,
        "highest_severity": (
            preview.highest_severity.value
            if preview.highest_severity is not None
            else None
        ),
        "issue_codes": sorted({issue.code for issue in preview.issues}),
        "driver_validation_counts": dict(sorted(driver_val_counts.items())),
        "hub_summary_validation_counts": dict(sorted(hub_val_counts.items())),
        "schedule_cross_check_counts": {
            "driving_on_absence_count": driving_on_absence_count,
            "missing_samsara_count": missing_samsara_count,
        },
    }


@dataclass(frozen=True)
class StagedBatchIdentityResult:
    """Session-bound result of staging a Samsara import batch and identity rows (`26b`)."""

    guarded_context: GuardedImportCommitContext
    is_noop_duplicate: bool
    batch_id: int | None
    existing_committed_batch_id: int | None
    effective_window: DateWindow
    resolved_identities_by_source_key: Mapping[str, CanonicalDriverIdentity]
    provisional_to_real_identity_map: Mapping[str, CanonicalDriverIdentity]
    created_archived_driver_ids: tuple[int, ...] = ()
    reused_archived_driver_ids: tuple[int, ...] = ()
    upserted_mapping_ids: tuple[int, ...] = ()
    staged_basenames: tuple[str, ...] = ()


async def stage_import_batch_and_identities_in_session(
    session: AsyncSession,
    guarded_ctx: GuardedImportCommitContext,
    *,
    auth_context: AuthContext | None,
) -> StagedBatchIdentityResult:
    """Stages sanitized batch provenance and identity rows inside the caller's transaction (`26b`).

    - Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
    - Returns `is_noop_duplicate=True` with ZERO writes on exact committed `(digest, window)`
      duplicates or all-unchanged no-ops with zero new/changed identity writes.
    - Stages `SamsaraImportBatchORM(status='preview')`, `PerformanceArchivedDriverORM`, and
      `SamsaraDriverMappingORM` via `src.samsara_import_store` (flush only, NEVER commits).
    - NEVER inserts, updates, or promotes any row in `driver_profiles`.
    - Maps provisional archived identities to real DB `archived:<id>` identities for `26c`.
    """
    # 1. Fail-closed Dispatch Manager authorization & input validation BEFORE ANY SQL.
    ctx = require_explicit_manager(auth_context)
    if not isinstance(guarded_ctx, GuardedImportCommitContext):
        raise TypeError(
            "guarded_ctx must be a GuardedImportCommitContext, "
            f"got {type(guarded_ctx).__name__}."
        )
    caller_actor = format_manager_actor(ctx)
    if caller_actor != guarded_ctx.actor:
        raise ValueError(
            "Caller manager identity does not match the guarded commit context actor."
        )

    reconciled = guarded_ctx.reconciled
    proposal = reconciled.proposal
    effective_window = (
        proposal.covered_window
        or proposal.selected_window
        or DateWindow(
            start_date=guarded_ctx.preview_bundle.as_of_date,
            end_date=guarded_ctx.preview_bundle.as_of_date,
        )
    )

    # 2. Exact committed `(content_set_digest, window)` duplicate guard (live DB re-check).
    existing_dup_batch_id = await find_active_committed_batch_by_digest_in_session(
        session,
        content_set_digest=proposal.source_digest,
        window=effective_window,
        auth_context=ctx,
    )
    if existing_dup_batch_id is not None:
        return StagedBatchIdentityResult(
            guarded_context=guarded_ctx,
            is_noop_duplicate=True,
            batch_id=None,
            existing_committed_batch_id=existing_dup_batch_id,
            effective_window=effective_window,
            resolved_identities_by_source_key=MappingProxyType(
                dict(proposal.resolved_identities_by_source_key)
            ),
            provisional_to_real_identity_map=MappingProxyType({}),
        )

    # 3. Validate & plan identity writes read-only BEFORE staging any batch/archive/mapping row.
    candidates_by_key = {
        cand.source_identity_key: cand
        for cand in proposal.identity_classification.candidates
    }
    identity_plan = await plan_identity_decision_writes_in_session(
        session,
        decisions=proposal.identity_decisions,
        candidates_by_source_key=candidates_by_key,
        auth_context=ctx,
    )

    # 4. All-unchanged no-op guard (zero shift inserts/updates AND zero identity writes).
    if (
        proposal.shift_match.insert_count == 0
        and proposal.shift_match.update_count == 0
        and not identity_plan.has_effective_writes
    ):
        return StagedBatchIdentityResult(
            guarded_context=guarded_ctx,
            is_noop_duplicate=True,
            batch_id=None,
            existing_committed_batch_id=None,
            effective_window=effective_window,
            resolved_identities_by_source_key=MappingProxyType(
                dict(proposal.resolved_identities_by_source_key)
            ),
            provisional_to_real_identity_map=MappingProxyType({}),
        )

    # 5. Stage sanitized `SamsaraImportBatchORM(status='preview')` (flush only, NO commit).
    sanitized_basenames: list[str] = []
    file_hashes: dict[str, str] = {}
    for parsed_file in proposal.parsed_bundle.files:
        safe_name = sanitize_upload_filename(parsed_file.filename)
        sanitized_basenames.append(safe_name)
        key_name = safe_name
        suffix = 2
        while key_name in file_hashes:
            key_name = f"{safe_name}#{suffix}"
            suffix += 1
        file_hashes[key_name] = parsed_file.sha256

    reconciliation_payload = _build_sanitized_reconciliation_payload(guarded_ctx)
    batch_id = await stage_import_batch_row_in_session(
        session,
        window=effective_window,
        source_basenames=sanitized_basenames,
        file_sha256_hashes=file_hashes,
        content_set_digest=proposal.source_digest,
        reconciliation_payload=reconciliation_payload,
        inserted_shift_count=proposal.shift_match.insert_count,
        updated_shift_count=proposal.shift_match.update_count,
        unchanged_shift_count=proposal.shift_match.unchanged_count,
        skipped_shift_count=proposal.shift_match.skipped_count,
        preview_digest=guarded_ctx.preview.preview_fingerprint,
        auth_context=ctx,
    )

    # 6. Apply validated archived-driver & mapping writes inside the SAME transaction.
    identity_writes = await stage_identity_write_plan_in_session(
        session,
        identity_plan,
        auth_context=ctx,
    )

    # 7. Merge real persisted identities & map provisional archived keys -> real `archived:<id>`.
    merged_resolved: dict[str, CanonicalDriverIdentity] = dict(
        proposal.resolved_identities_by_source_key
    )
    merged_resolved.update(identity_writes.resolved_by_source_key)

    provisional_to_real: dict[str, CanonicalDriverIdentity] = {}
    for (
        skey,
        prov_ident,
    ) in proposal.provisional_archived_identities_by_source_key.items():
        real_ident = merged_resolved.get(skey)
        if real_ident is not None:
            provisional_to_real[prov_ident.canonical_key] = real_ident

    return StagedBatchIdentityResult(
        guarded_context=guarded_ctx,
        is_noop_duplicate=False,
        batch_id=batch_id,
        existing_committed_batch_id=None,
        effective_window=effective_window,
        resolved_identities_by_source_key=MappingProxyType(merged_resolved),
        provisional_to_real_identity_map=MappingProxyType(provisional_to_real),
        created_archived_driver_ids=identity_writes.created_archived_driver_ids,
        reused_archived_driver_ids=identity_writes.reused_archived_driver_ids,
        upserted_mapping_ids=identity_writes.upserted_mapping_ids,
        staged_basenames=tuple(sanitized_basenames),
    )


@dataclass(frozen=True)
class StagedShiftSummaryResult:
    """Session-bound result of staging shift records, revisions, and summaries (`26c`)."""

    batch_id: int | None
    is_noop_duplicate: bool
    inserted_shift_ids: tuple[int, ...] = ()
    updated_shift_ids: tuple[int, ...] = ()
    revision_ids: tuple[int, ...] = ()
    driver_summary_ids: tuple[int, ...] = ()
    hub_summary_ids: tuple[int, ...] = ()
    inserted_shift_count: int = 0
    updated_shift_count: int = 0
    unchanged_shift_count: int = 0
    skipped_shift_count: int = 0


def _remap_driver_summaries_for_storage(
    driver_summaries: Sequence[SamsaraDriverSummaryDTO],
    accepted_shifts_in_window: Sequence[SamsaraShiftRecordDTO],
    provisional_to_real: Mapping[str, CanonicalDriverIdentity],
) -> tuple[SamsaraDriverSummaryDTO, ...]:
    """Remaps provisional archived keys on CSV 1 summaries and updates validated fingerprints."""
    if not driver_summaries:
        return ()

    remapped_shifts_by_key: dict[str, list[SamsaraShiftRecordDTO]] = {}
    if provisional_to_real:
        for shift in accepted_shifts_in_window:
            real_ident = provisional_to_real.get(
                shift.driver_identity.canonical_key, shift.driver_identity
            )
            if real_ident.canonical_key != shift.driver_identity.canonical_key:
                real_nat_key = compute_natural_shift_key(
                    driver_identity=real_ident,
                    shift_date=shift.shift_date,
                    on_duty_start_utc=shift.on_duty_start_utc,
                    first_drive_departure_utc=shift.first_drive_departure_utc,
                    last_drive_return_utc=shift.last_drive_return_utc,
                    off_duty_utc=shift.off_duty_utc,
                    samsara_shift_id=shift.samsara_shift_id,
                )
                remapped_shift = replace(
                    shift,
                    driver_identity=real_ident,
                    natural_shift_key=real_nat_key,
                )
            else:
                remapped_shift = shift
            remapped_shifts_by_key.setdefault(real_ident.canonical_key, []).append(
                remapped_shift
            )

    remapped: list[SamsaraDriverSummaryDTO] = []
    for summary in driver_summaries:
        orig_ident = summary.resolved_identity
        if orig_ident is None:
            remapped.append(summary)
            continue
        real_ident = provisional_to_real.get(orig_ident.canonical_key, orig_ident)
        if real_ident.canonical_key == orig_ident.canonical_key:
            remapped.append(summary)
            continue

        new_fp = summary.covered_row_fingerprint
        if summary.validation_result is SummaryValidationResult.VALIDATED:
            driver_shifts = remapped_shifts_by_key.get(real_ident.canonical_key, [])
            new_fp = compute_covered_row_fingerprint(
                driver_shifts, summary.reporting_window
            )
        remapped.append(
            replace(
                summary,
                resolved_identity=real_ident,
                covered_row_fingerprint=new_fp,
            )
        )
    return tuple(remapped)


async def stage_shift_and_summary_writes_in_session(
    session: AsyncSession,
    guarded_ctx: GuardedImportCommitContext,
    staged_batch: StagedBatchIdentityResult,
    *,
    auth_context: AuthContext | None,
) -> StagedShiftSummaryResult:
    """Stages exact shift inserts/updates, immutable revisions, and summaries (`26c`).

    - Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
    - Returns zero writes on `staged_batch.is_noop_duplicate`.
    - Remaps every provisional archived identity to the real DB `archived:<id>` key and
      recomputes `natural_shift_key` and validated summary fingerprints accordingly.
    - Flushes strictly inside the caller's transaction (NEVER calls `session.commit()`).
    """
    ctx = require_explicit_manager(auth_context)
    if not isinstance(guarded_ctx, GuardedImportCommitContext):
        raise TypeError(
            "guarded_ctx must be a GuardedImportCommitContext, "
            f"got {type(guarded_ctx).__name__}."
        )
    if not isinstance(staged_batch, StagedBatchIdentityResult):
        raise TypeError(
            "staged_batch must be a StagedBatchIdentityResult, "
            f"got {type(staged_batch).__name__}."
        )
    if staged_batch.guarded_context != guarded_ctx:
        raise ValueError(
            "staged_batch.guarded_context does not match the supplied guarded_ctx."
        )
    if format_manager_actor(ctx) != guarded_ctx.actor:
        raise ValueError(
            "Caller manager identity does not match the guarded commit context actor."
        )

    reconciled = guarded_ctx.reconciled
    proposal = reconciled.proposal

    if staged_batch.is_noop_duplicate:
        return StagedShiftSummaryResult(
            batch_id=None,
            is_noop_duplicate=True,
            unchanged_shift_count=proposal.shift_match.unchanged_count,
            skipped_shift_count=proposal.shift_match.skipped_count,
        )

    if staged_batch.batch_id is None:
        raise ValueError(
            "staged_batch.batch_id must be set when is_noop_duplicate is False."
        )

    shift_writes = await stage_shift_records_and_revisions_in_session(
        session,
        batch_id=staged_batch.batch_id,
        shift_diffs=proposal.shift_match.diffs,
        provisional_to_real_identity_map=staged_batch.provisional_to_real_identity_map,
        auth_context=ctx,
    )

    remapped_driver_summaries = _remap_driver_summaries_for_storage(
        reconciled.driver_summaries,
        reconciled.accepted_shifts_in_window,
        staged_batch.provisional_to_real_identity_map,
    )
    summary_writes = await stage_import_summaries_in_session(
        session,
        batch_id=staged_batch.batch_id,
        driver_summaries=remapped_driver_summaries,
        hub_summaries=reconciled.hub_summaries,
        auth_context=ctx,
    )

    return StagedShiftSummaryResult(
        batch_id=staged_batch.batch_id,
        is_noop_duplicate=False,
        inserted_shift_ids=shift_writes.inserted_shift_ids,
        updated_shift_ids=shift_writes.updated_shift_ids,
        revision_ids=shift_writes.revision_ids,
        driver_summary_ids=summary_writes.driver_summary_ids,
        hub_summary_ids=summary_writes.hub_summary_ids,
        inserted_shift_count=len(shift_writes.inserted_shift_ids),
        updated_shift_count=len(shift_writes.updated_shift_ids),
        unchanged_shift_count=proposal.shift_match.unchanged_count,
        skipped_shift_count=proposal.shift_match.skipped_count,
    )


# ==============================================================================
# ROW 26d — COMPLETE ATOMIC IMPORT COMMIT & POST-COMMIT CACHE INVALIDATION
# ==============================================================================


@dataclass(frozen=True)
class SamsaraImportCommitResult:
    """Immutable result of an atomic Samsara CSV import commit (Row `26d`)."""

    committed: bool
    is_noop_duplicate: bool
    actor: str
    batch_id: int | None
    existing_committed_batch_id: int | None
    batch_status: str | None
    effective_window: DateWindow
    source_digest: str
    preview_fingerprint: str
    committed_at_utc: datetime | None
    yellow_acknowledgement_record: Mapping[str, object] | None
    acknowledged_yellow_issue_ids: tuple[str, ...]
    created_archived_driver_ids: tuple[int, ...] = ()
    reused_archived_driver_ids: tuple[int, ...] = ()
    upserted_mapping_ids: tuple[int, ...] = ()
    staged_basenames: tuple[str, ...] = ()
    inserted_shift_ids: tuple[int, ...] = ()
    updated_shift_ids: tuple[int, ...] = ()
    revision_ids: tuple[int, ...] = ()
    driver_summary_ids: tuple[int, ...] = ()
    hub_summary_ids: tuple[int, ...] = ()
    inserted_shift_count: int = 0
    updated_shift_count: int = 0
    unchanged_shift_count: int = 0
    skipped_shift_count: int = 0
    ranking_snapshot: RankingSnapshotDTO | None = None
    cache_epoch: int | None = None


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


async def commit_samsara_import_in_session(
    session: AsyncSession,
    uploads: Sequence[RawCsvUpload],
    *,
    acknowledgement: SamsaraImportAcknowledgement,
    auth_context: AuthContext | None,
    selected_window: DateWindow | None = None,
    identity_decisions: Sequence[IdentityDecision] = (),
    shift_match_decisions: Sequence[ShiftMatchDecision] = (),
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    limits: CsvImportLimits | None = None,
    extra_aliases: Mapping[str, str] | None = None,
    snapshot_event_id: str | None = None,
) -> SamsaraImportCommitResult:
    """Executes the full D-008 atomic Samsara import pipeline inside a caller-owned session.

    - Enforces `require_explicit_manager(auth_context)` and input checks BEFORE ANY SQL.
    - Runs `prepare_guarded_import_commit_in_session` ->
      `stage_import_batch_and_identities_in_session` ->
      `stage_shift_and_summary_writes_in_session` ->
      `finalize_import_batch_in_session` ->
      `append_ranking_snapshot_in_session` inside ONE transaction.
    - Returns `is_noop_duplicate=True` with 0 writes and `ranking_snapshot=None` on exact
      committed `(content_set_digest, window)` duplicates or all-unchanged uploads.
    - Flushes everything without self-committing (`committed=False`, `cache_epoch=None`);
      the caller owns `session.commit()` / `session.rollback()` and post-commit invalidation.
    """
    ctx = require_explicit_manager(auth_context)
    _validate_acknowledgement_input(acknowledgement)
    cleaned_event_id = _validate_optional_snapshot_event_id(snapshot_event_id)

    guarded_ctx = await prepare_guarded_import_commit_in_session(
        session,
        uploads,
        acknowledgement=acknowledgement,
        auth_context=ctx,
        selected_window=selected_window,
        identity_decisions=identity_decisions,
        shift_match_decisions=shift_match_decisions,
        drivers=drivers,
        as_of_date=as_of_date,
        limits=limits,
        extra_aliases=extra_aliases,
    )

    staged_batch = await stage_import_batch_and_identities_in_session(
        session,
        guarded_ctx,
        auth_context=ctx,
    )
    proposal = guarded_ctx.reconciled.proposal

    if staged_batch.is_noop_duplicate:
        return SamsaraImportCommitResult(
            committed=False,
            is_noop_duplicate=True,
            actor=guarded_ctx.actor,
            batch_id=None,
            existing_committed_batch_id=staged_batch.existing_committed_batch_id,
            batch_status=None,
            effective_window=staged_batch.effective_window,
            source_digest=proposal.source_digest,
            preview_fingerprint=guarded_ctx.preview.preview_fingerprint,
            committed_at_utc=None,
            yellow_acknowledgement_record=None,
            acknowledged_yellow_issue_ids=(),
            unchanged_shift_count=proposal.shift_match.unchanged_count,
            skipped_shift_count=proposal.shift_match.skipped_count,
            ranking_snapshot=None,
            cache_epoch=None,
        )

    assert staged_batch.batch_id is not None
    staged_shifts = await stage_shift_and_summary_writes_in_session(
        session,
        guarded_ctx,
        staged_batch,
        auth_context=ctx,
    )

    committed_at_utc = datetime.now(UTC)
    finalized_batch = await finalize_import_batch_in_session(
        session,
        batch_id=staged_batch.batch_id,
        committed_at_utc=committed_at_utc,
        yellow_acknowledgements_payload=guarded_ctx.yellow_acknowledgement_record,
        inserted_shift_count=staged_shifts.inserted_shift_count,
        updated_shift_count=staged_shifts.updated_shift_count,
        unchanged_shift_count=staged_shifts.unchanged_shift_count,
        skipped_shift_count=staged_shifts.skipped_shift_count,
        auth_context=ctx,
    )

    resolved_event_id = (
        cleaned_event_id
        if cleaned_event_id is not None
        else f"{CAUSE_SAMSARA_IMPORT}:batch:{finalized_batch.batch_id}"
    )
    ranking_snapshot = await append_ranking_snapshot_in_session(
        session,
        cause=CAUSE_SAMSARA_IMPORT,
        auth_context=ctx,
        drivers=drivers,
        as_of_date=guarded_ctx.preview_bundle.as_of_date,
        event_id=resolved_event_id,
        import_batch_id=finalized_batch.batch_id,
        input_summary_extra={
            "import_batch_id": finalized_batch.batch_id,
            "source_digest": proposal.source_digest,
            "preview_fingerprint": guarded_ctx.preview.preview_fingerprint,
            "inserted_shift_count": staged_shifts.inserted_shift_count,
            "updated_shift_count": staged_shifts.updated_shift_count,
            "unchanged_shift_count": staged_shifts.unchanged_shift_count,
            "skipped_shift_count": staged_shifts.skipped_shift_count,
        },
    )

    return SamsaraImportCommitResult(
        committed=False,
        is_noop_duplicate=False,
        actor=guarded_ctx.actor,
        batch_id=finalized_batch.batch_id,
        existing_committed_batch_id=None,
        batch_status=finalized_batch.status,
        effective_window=staged_batch.effective_window,
        source_digest=proposal.source_digest,
        preview_fingerprint=guarded_ctx.preview.preview_fingerprint,
        committed_at_utc=finalized_batch.committed_at_utc,
        yellow_acknowledgement_record=guarded_ctx.yellow_acknowledgement_record,
        acknowledged_yellow_issue_ids=guarded_ctx.acknowledged_yellow_issue_ids,
        created_archived_driver_ids=staged_batch.created_archived_driver_ids,
        reused_archived_driver_ids=staged_batch.reused_archived_driver_ids,
        upserted_mapping_ids=staged_batch.upserted_mapping_ids,
        staged_basenames=staged_batch.staged_basenames,
        inserted_shift_ids=staged_shifts.inserted_shift_ids,
        updated_shift_ids=staged_shifts.updated_shift_ids,
        revision_ids=staged_shifts.revision_ids,
        driver_summary_ids=staged_shifts.driver_summary_ids,
        hub_summary_ids=staged_shifts.hub_summary_ids,
        inserted_shift_count=staged_shifts.inserted_shift_count,
        updated_shift_count=staged_shifts.updated_shift_count,
        unchanged_shift_count=staged_shifts.unchanged_shift_count,
        skipped_shift_count=staged_shifts.skipped_shift_count,
        ranking_snapshot=ranking_snapshot,
        cache_epoch=None,
    )


async def commit_samsara_import(
    uploads: Sequence[RawCsvUpload],
    *,
    acknowledgement: SamsaraImportAcknowledgement,
    auth_context: AuthContext | None,
    selected_window: DateWindow | None = None,
    identity_decisions: Sequence[IdentityDecision] = (),
    shift_match_decisions: Sequence[ShiftMatchDecision] = (),
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    limits: CsvImportLimits | None = None,
    extra_aliases: Mapping[str, str] | None = None,
    snapshot_event_id: str | None = None,
    session_factory: SessionFactory | None = None,
    on_commit_success: Callable[[SamsaraImportCommitResult], None] | None = None,
) -> SamsaraImportCommitResult:
    """Commits a reviewed Samsara CSV import in ONE atomic transaction with post-commit invalidation.

    - Enforces `require_explicit_manager(auth_context)` and input validation BEFORE opening
      any database session or executing SQL.
    - Runs the entire guarded pipeline (`26a` -> `26b` -> `26c` -> finalize batch ->
      `append_ranking_snapshot_in_session`) inside ONE transaction and commits ONCE.
    - On exact duplicate / all-unchanged no-op, writes 0 rows/snapshots and does NOT bump
      the cache epoch or fire `on_commit_success`.
    - On any validation, lock, DB, or snapshot failure, rolls back the entire transaction
      and leaves the cache epoch and `on_commit_success` untouched.
    - Increments `get_samsara_import_cache_epoch()` and invokes `on_commit_success`
      STRICTLY AFTER `commit()` succeeds.
    """
    ctx = require_explicit_manager(auth_context)
    _validate_acknowledgement_input(acknowledgement)
    if as_of_date is not None and (
        not isinstance(as_of_date, date) or isinstance(as_of_date, datetime)
    ):
        raise TypeError(
            f"as_of_date must be datetime.date or None, got {type(as_of_date).__name__}."
        )
    cleaned_event_id = _validate_optional_snapshot_event_id(snapshot_event_id)
    if on_commit_success is not None and not callable(on_commit_success):
        raise TypeError(
            "on_commit_success must be callable or None, "
            f"got {type(on_commit_success).__name__}."
        )

    async def _run_in_db(db: AsyncSession) -> SamsaraImportCommitResult:
        try:
            staged_result = await commit_samsara_import_in_session(
                db,
                uploads,
                acknowledgement=acknowledgement,
                auth_context=ctx,
                selected_window=selected_window,
                identity_decisions=identity_decisions,
                shift_match_decisions=shift_match_decisions,
                drivers=drivers,
                as_of_date=as_of_date,
                limits=limits,
                extra_aliases=extra_aliases,
                snapshot_event_id=cleaned_event_id,
            )
            if staged_result.is_noop_duplicate:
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

    if tx_result.is_noop_duplicate:
        return replace(
            tx_result,
            committed=False,
            cache_epoch=get_samsara_import_cache_epoch(),
        )

    # Strictly post-commit: DB transaction is now durably committed.
    new_epoch = _bump_samsara_import_cache_epoch()
    final_result = replace(
        tx_result,
        committed=True,
        cache_epoch=new_epoch,
    )
    if on_commit_success is not None:
        on_commit_success(final_result)
    return final_result
