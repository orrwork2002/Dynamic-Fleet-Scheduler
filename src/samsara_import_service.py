"""D-008 guarded Samsara import commit transaction entry & consent gates (Row 26a).

Implements the server-side authorization, D-008 locking, freshness, RED-blocking,
and YELLOW explicit-acknowledgement gate (`prepare_guarded_import_commit_in_session`)
that precedes every transactional Samsara import commit (`D-008`, `D-014h`):
- Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
- Validates `SamsaraImportAcknowledgement` and `reviewed_preview_fingerprint` via
  `validate_reviewed_fingerprint` BEFORE ANY SQL.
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

Zero `streamlit` imports. Row `26a` performs ZERO DB writes and intentionally exposes
NO public commit entrypoint (`commit_samsara_import` belongs to Row `26d`).
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from types import MappingProxyType

from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import AuthContext, format_manager_actor, require_explicit_manager
from src.models import DriverProfile
from src.performance_models import DateWindow, IdentityDecision, ImportPreviewResult
from src.ranking_store import _acquire_d008_system_lock
from src.samsara_csv import CsvImportLimits, RawCsvUpload, ShiftMatchDecision
from src.samsara_preview import (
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
    "SamsaraImportStalePreviewError",
    "prepare_guarded_import_commit_in_session",
]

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
