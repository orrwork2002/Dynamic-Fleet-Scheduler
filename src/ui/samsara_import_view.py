"""Manager-only Samsara CSV upload, identity resolution, preview & guarded commit view (`src/ui/samsara_import_view.py`, Rows 32a–33b).

Enforces fail-closed server-side `require_explicit_manager(auth_context)` before
any DB query or UI render, loads the copyable export prompt verbatim from
`docs/SAMSARA_AI_EXPORT_PROMPT.md`, accepts 1..N CSV files in any order/filename
via a single dropzone, routes strictly by headers via `src/samsara_preview.py`,
provides explicit `Map to Active Driver`, `Archived`, and `Skip` identity
resolution controls keyed by stable `source_identity_key`, exposes interactive
`ShiftMatchDecision` controls when ambiguous/anchor-changed shift matches occur,
renders the full Three-Tier Preview Contract (Red / Yellow / Green-Blue status,
categorized issues with expected/computed/delta/unit/source/remedy, Before ->
After shift diffs, driver validation & speed coverage summary, hub reconciliation
summary, and legacy vs scorecard ranking impact), enforces explicit Yellow
acknowledgement with automatic consent reset on every preview change, commits
deliberately and atomically through `src/samsara_import_service.py` (never
auto-submitting), handles stale previews, duplicate submits, and snapshot write
failures cleanly, and never persists raw uploaded CSV bytes.

Owns `samsara_*` widget/session keys exclusively. Zero `sqlalchemy`,
`src.database`, `src.samsara_import_store`, or `src.performance_store` imports.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

import pandas as pd
import streamlit as st

from src.auth import AuthContext, AuthorizationError, require_explicit_manager
from src.history_store import run_async
from src.models import get_hub_today
from src.performance_engine import (
    SPEEDING_BRIDGE_LABEL,
    SPEEDING_EXACT_LABEL,
    SPEEDING_UNAVAILABLE_LABEL,
    format_seconds_hm,
)
from src.performance_models import (
    CsvFileKind,
    DateWindow,
    DriverIdentityKind,
    IdentityCandidate,
    IdentityDecision,
    IdentityResolutionAction,
    ImportPreviewResult,
    PreviewIssue,
    PreviewSeverity,
    ShiftDiffOperation,
    SpeedingProvenance,
    SummaryValidationResult,
)
from src.performance_service import SessionFactory
from src.samsara_csv import (
    ParsedShiftRow,
    RawCsvUpload,
    ShiftMatchDecision,
    compute_batch_source_digest,
    compute_file_sha256,
    sanitize_upload_filename,
)
from src.samsara_import_service import (
    SamsaraImportAcknowledgement,
    SamsaraImportAcknowledgementRequiredError,
    SamsaraImportBlockedError,
    SamsaraImportCommitResult,
    SamsaraImportStalePreviewError,
    commit_samsara_import,
)
from src.samsara_preview import (
    CROSS_CHECK_ISSUE_CODES,
    ISSUE_CODE_SAMSARA_ON_ABSENCE,
    ISSUE_CODE_SCHEDULED_MISSING_SAMSARA,
    ImportProposal,
    SamsaraImportPreviewBundle,
    build_samsara_import_preview,
    resolve_import_proposal,
)
from src.ui.samsara_import_history import (
    SamsaraImportHistoryResult,
    render_samsara_import_history,
)

logger = logging.getLogger(__name__)

SAMSARA_EXPORT_PROMPT_PATH: Path = (
    Path(__file__).resolve().parents[2] / "docs" / "SAMSARA_AI_EXPORT_PROMPT.md"
)

SAMSARA_UPLOAD_SIGNATURE_KEY: str = "samsara_upload_signature"
SAMSARA_IDENTITY_DECISIONS_KEY: str = "samsara_identity_decisions"
SAMSARA_IDENTITY_DECISIONS_DIGEST_KEY: str = "samsara_identity_decisions_digest"
SAMSARA_SHIFT_DECISIONS_KEY: str = "samsara_shift_decisions"
SAMSARA_SHIFT_DECISIONS_DIGEST_KEY: str = "samsara_shift_decisions_digest"
SAMSARA_LAST_PREVIEW_FINGERPRINT_KEY: str = "samsara_last_preview_fingerprint"
SAMSARA_LAST_PREVIEW_META_KEY: str = "samsara_last_preview_meta"
SAMSARA_YELLOW_ACK_KEY: str = "samsara_yellow_ack"
SAMSARA_ACK_FINGERPRINT_KEY: str = "samsara_ack_fingerprint"
SAMSARA_PENDING_ACK_RESET_KEY: str = "samsara_pending_ack_reset"
SAMSARA_COMMIT_BUTTON_KEY: str = "samsara_commit_btn"
SAMSARA_COMMITTED_FINGERPRINT_KEY: str = "samsara_committed_fingerprint"
SAMSARA_LAST_COMMIT_SUMMARY_KEY: str = "samsara_last_commit_summary"
SAMSARA_CROSSCHECK_DRIVER_SELECT_KEY: str = "samsara_crosscheck_followup_driver"
SAMSARA_CROSSCHECK_SCORECARD_BTN_KEY: str = "samsara_crosscheck_open_scorecard_btn"
SAMSARA_CROSSCHECK_EXCEPTIONS_BTN_KEY: str = "samsara_crosscheck_open_exceptions_btn"
SAMSARA_CROSSCHECK_PER_DRIVER_TOGGLE_KEY: str = (
    "samsara_crosscheck_per_driver_shortcuts"
)

SAMSARA_CONSENT_STATE_KEYS: tuple[str, ...] = (
    SAMSARA_YELLOW_ACK_KEY,
    SAMSARA_ACK_FINGERPRINT_KEY,
    "samsara_preview_fingerprint",
    "samsara_preview_result",
)

SAMSARA_DERIVED_STATE_KEYS: tuple[str, ...] = (
    SAMSARA_IDENTITY_DECISIONS_KEY,
    SAMSARA_IDENTITY_DECISIONS_DIGEST_KEY,
    SAMSARA_SHIFT_DECISIONS_KEY,
    SAMSARA_SHIFT_DECISIONS_DIGEST_KEY,
    SAMSARA_LAST_PREVIEW_FINGERPRINT_KEY,
    SAMSARA_LAST_PREVIEW_META_KEY,
    SAMSARA_PENDING_ACK_RESET_KEY,
    SAMSARA_COMMITTED_FINGERPRINT_KEY,
    SAMSARA_LAST_COMMIT_SUMMARY_KEY,
    *SAMSARA_CONSENT_STATE_KEYS,
    "samsara_commit_status",
    "samsara_commit_error",
    "samsara_last_error",
)

SAMSARA_DERIVED_STATE_PREFIXES: tuple[str, ...] = (
    "samsara_identity_",
    "samsara_id_action_",
    "samsara_id_target_",
    "samsara_id_archive_",
    "samsara_shift_decision_",
    "samsara_shift_match_",
    "samsara_crosscheck_",
)

CSV_FILE_KIND_LABELS: dict[CsvFileKind | None, str] = {
    CsvFileKind.DRIVER_SUMMARY: "CSV 1 · Driver Summary",
    CsvFileKind.SHIFT_RECORDS: "CSV 2 · Shift Detail",
    CsvFileKind.HUB_SUMMARY: "CSV 3 · Hub Summary",
    None: "Unrecognized",
}

PREVIEW_SEVERITY_LABELS: dict[PreviewSeverity | None, str] = {
    PreviewSeverity.RED: "🔴 Red · Fix Required",
    PreviewSeverity.YELLOW: "🟡 Yellow · Review & Acknowledge",
    PreviewSeverity.GREEN_BLUE: "🟢 Green / Blue · Handled Automatically",
    None: "🟢 Green / Blue · Handled Automatically",
}

VALIDATION_STATUS_LABELS: dict[SummaryValidationResult, str] = {
    SummaryValidationResult.VALIDATED: "Matched",
    SummaryValidationResult.MISMATCHED: "Mismatched",
    SummaryValidationResult.UNVALIDATED: "Unvalidated",
    SummaryValidationResult.SKIPPED: "Skipped",
}

SHIFT_MATCH_ISSUE_CODES: frozenset[str] = frozenset(
    {
        "CHANGED_SHIFT_ANCHOR_REQUIRES_DECISION",
        "NEWLY_SUPPLIED_SHIFT_ID_REQUIRES_DECISION",
        "AMBIGUOUS_SHIFT_MATCH",
        "INVALID_SHIFT_MATCH_TARGET",
    }
)

SHIFT_MATCH_ACTION_OPTIONS: tuple[str, ...] = (
    "unresolved",
    "match_existing",
    "insert_new",
)

SHIFT_MATCH_ACTION_LABELS: dict[str, str] = {
    "unresolved": "— Select shift match action —",
    "match_existing": "Update Existing Shift",
    "insert_new": "Insert as New Shift",
}

_DURATION_DIFF_FIELDS: frozenset[str] = frozenset(
    {
        "driving_seconds",
        "break_seconds",
        "speeding_seconds",
        "on_duty_seconds",
        "speed_tracked_seconds",
    }
)

_SENTINEL_FILENAMES: frozenset[str] = frozenset({"(batch)", "(existing)"})

IDENTITY_ACTION_OPTIONS: tuple[str, ...] = (
    "unresolved",
    IdentityResolutionAction.MAP.value,
    IdentityResolutionAction.ARCHIVE.value,
    IdentityResolutionAction.SKIP.value,
)

IDENTITY_ACTION_LABELS: dict[str, str] = {
    "unresolved": "— Select resolution —",
    IdentityResolutionAction.MAP.value: "Map to Active Driver",
    IdentityResolutionAction.ARCHIVE.value: "Archived",
    IdentityResolutionAction.SKIP.value: "Skip",
}


@dataclass(frozen=True)
class DetectedUploadFileSummary:
    """Sanitized metadata for one uploaded CSV file (never holds raw file bytes)."""

    filename: str
    file_kind: CsvFileKind | None
    file_kind_label: str
    row_count: int
    sha256: str
    has_red_issues: bool


@dataclass(frozen=True)
class PreviewIssueDisplayRow:
    """Sanitized display model for one `PreviewIssue` row."""

    issue_id: str
    severity: PreviewSeverity
    severity_label: str
    code: str
    filename: str
    physical_row: int | None
    field_name: str
    driver_or_shift_alias: str
    reason: str
    expected_value: str
    computed_value: str
    delta_value: str
    unit: str
    source_label: str
    remedy: str


@dataclass(frozen=True)
class ShiftBeforeAfterDisplayRow:
    """Sanitized Before -> After display row for one historical CSV 2 shift modification."""

    driver_label: str
    shift_date: date
    logical_shift_key: str
    field_name: str
    before_value: str
    after_value: str
    change_summary: str


@dataclass(frozen=True)
class DriverValidationDisplayRow:
    """Per-driver summary reconciliation and speed-coverage display row."""

    source_identity_key: str
    driver_label: str
    resolved_label: str
    validation_result: SummaryValidationResult
    validation_label: str
    speed_bridge_eligible: bool
    speed_coverage_label: str
    reasons: str


@dataclass(frozen=True)
class HubSummaryDisplayRow:
    """Hub reconciliation display row derived from CSV 3 summaries."""

    metric_name: str
    value_text: str
    unit: str
    validation_result: SummaryValidationResult
    validation_label: str
    validation_delta: str
    basis_note: str


@dataclass(frozen=True)
class RankingImpactDisplayRow:
    """Before -> After ranking impact display row for `legacy` or `scorecard` mode."""

    driver_name: str
    shift_type: str
    mode: str
    mode_label: str
    before_rank: int | None
    after_rank: int | None
    rank_delta: int | None
    rank_transition: str
    before_score: float | None
    after_score: float | None
    score_delta: float | None
    score_transition: str
    before_tier: int | None
    after_tier: int | None
    tier_transition: str
    changed: bool


@dataclass(frozen=True)
class SamsaraPreviewDisplayModel:
    """Pure, sanitized three-tier preview display model (Row 33a, strictly read-only)."""

    highest_severity: PreviewSeverity | None
    highest_severity_label: str
    status_headline: str
    action_guidance: str
    is_blocked: bool
    requires_yellow_ack: bool
    is_noop: bool
    red_count: int
    yellow_count: int
    green_blue_count: int
    insert_count: int
    update_count: int
    unchanged_count: int
    skipped_count: int
    incomplete_duty_count: int
    preview_fingerprint: str
    source_digest: str
    covered_window: DateWindow | None
    ranking_window: DateWindow
    red_issues: tuple[PreviewIssueDisplayRow, ...]
    yellow_issues: tuple[PreviewIssueDisplayRow, ...]
    green_blue_issues: tuple[PreviewIssueDisplayRow, ...]
    shift_before_after_rows: tuple[ShiftBeforeAfterDisplayRow, ...]
    driver_validation_rows: tuple[DriverValidationDisplayRow, ...]
    hub_summary_rows: tuple[HubSummaryDisplayRow, ...]
    ranking_impact_rows: tuple[RankingImpactDisplayRow, ...]
    generic_yellow_issues: tuple[PreviewIssueDisplayRow, ...] = ()
    cross_check_driving_on_absence_issues: tuple[PreviewIssueDisplayRow, ...] = ()
    cross_check_missing_samsara_issues: tuple[PreviewIssueDisplayRow, ...] = ()
    cross_check_flagged_drivers: tuple[str, ...] = ()

    @property
    def cross_check_count(self) -> int:
        return len(self.cross_check_driving_on_absence_issues) + len(
            self.cross_check_missing_samsara_issues
        )

    @property
    def has_cross_check_issues(self) -> bool:
        return self.cross_check_count > 0


@dataclass(frozen=True)
class SamsaraUploadViewResult:
    """Result returned by `render_samsara_import_view` (Rows 32a–33b)."""

    upload_signature: str
    stale_state_cleared: bool
    selected_window: DateWindow | None
    covered_window: DateWindow | None
    source_digest: str
    detected_files: tuple[DetectedUploadFileSummary, ...]
    file_kinds_present: tuple[CsvFileKind, ...]
    proposal: ImportProposal | None
    identity_decisions: Mapping[str, IdentityDecision] = field(
        default_factory=lambda: MappingProxyType({})
    )
    auto_resolved_identity_count: int = 0
    auto_skipped_identity_count: int = 0
    unresolved_identity_count: int = 0
    incomplete_duty_shift_count: int = 0
    consent_state_cleared: bool = False
    shift_match_decisions: Mapping[str, ShiftMatchDecision] = field(
        default_factory=lambda: MappingProxyType({})
    )
    preview_bundle: SamsaraImportPreviewBundle | None = None
    preview_result: ImportPreviewResult | None = None
    preview_display: SamsaraPreviewDisplayModel | None = None
    yellow_acknowledged: bool = False
    commit_enabled: bool = False
    commit_result: SamsaraImportCommitResult | None = None
    commit_error: str | None = None
    stale_preview_detected: bool = False
    fresh_preview_after_stale: ImportPreviewResult | None = None
    history_result: SamsaraImportHistoryResult | None = None


def identity_widget_key_token(source_identity_key: str) -> str:
    """Returns a deterministic widget-key suffix derived from `source_identity_key`."""
    return hashlib.sha256(source_identity_key.encode("utf-8")).hexdigest()[:16]


def shift_match_widget_key_token(incoming_row_key: str) -> str:
    """Returns a deterministic widget-key suffix derived from `incoming_row_key`."""
    return hashlib.sha256(incoming_row_key.encode("utf-8")).hexdigest()[:16]


def clear_stale_samsara_consent_state(
    session_state: MutableMapping[str, Any],
    *,
    include_widget_key: bool = True,
) -> bool:
    """Purges stale consent & preview-binding keys when decisions or preview change.

    Pass `include_widget_key=False` when clearing consent AFTER the
    `samsara_yellow_ack` checkbox widget has already been instantiated in the
    current Streamlit script run so we never mutate/delete an active widget key
    (schedules `samsara_pending_ack_reset=True` for pre-widget reset on rerun).
    """
    removed_any = False
    for key in SAMSARA_CONSENT_STATE_KEYS:
        if not include_widget_key and key == SAMSARA_YELLOW_ACK_KEY:
            continue
        if key in session_state:
            del session_state[key]
            removed_any = True
    if not include_widget_key:
        session_state[SAMSARA_PENDING_ACK_RESET_KEY] = True
        removed_any = True
    return removed_any


def compute_identity_decisions_digest(
    decisions: Mapping[str, IdentityDecision],
) -> str:
    """Computes a deterministic SHA-256 digest over current explicit identity decisions."""
    parts = [
        "|".join(
            [
                key,
                dec.action.value,
                dec.target_scheduler_driver_name or "",
                str(dec.archived_driver_id or ""),
                dec.archived_display_label or "",
                dec.external_samsara_id or "",
            ]
        )
        for key, dec in sorted(decisions.items())
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def compute_shift_match_decisions_digest(
    decisions: Mapping[str, ShiftMatchDecision],
) -> str:
    """Computes a deterministic SHA-256 digest over current shift-match decisions."""
    parts = [
        "|".join([key, dec.action, dec.target_logical_shift_key or ""])
        for key, dec in sorted(decisions.items())
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def get_stored_identity_decisions(
    session_state: Mapping[str, Any],
) -> dict[str, IdentityDecision]:
    """Reads stored `IdentityDecision` objects from `session_state`, ignoring invalid entries."""
    raw = session_state.get(SAMSARA_IDENTITY_DECISIONS_KEY)
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(k): v
        for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, IdentityDecision)
    }


def get_stored_shift_match_decisions(
    session_state: Mapping[str, Any],
) -> dict[str, ShiftMatchDecision]:
    """Reads stored `ShiftMatchDecision` objects from `session_state`, ignoring invalid entries."""
    raw = session_state.get(SAMSARA_SHIFT_DECISIONS_KEY)
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(k): v
        for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, ShiftMatchDecision)
    }


def format_preview_severity(severity: PreviewSeverity | None) -> str:
    """Formats a `PreviewSeverity` into its icon + text label."""
    return PREVIEW_SEVERITY_LABELS.get(
        severity, PREVIEW_SEVERITY_LABELS[PreviewSeverity.GREEN_BLUE]
    )


def format_validation_status(status: SummaryValidationResult) -> str:
    """Formats a `SummaryValidationResult` into its display label."""
    return VALIDATION_STATUS_LABELS.get(status, status.value.title())


def load_samsara_export_prompt_text(prompt_path: Path | None = None) -> str:
    """Loads the canonical Samsara AI export prompt verbatim from disk."""
    target = prompt_path if prompt_path is not None else SAMSARA_EXPORT_PROMPT_PATH
    return target.read_text(encoding="utf-8")


def format_csv_file_kind(file_kind: CsvFileKind | None) -> str:
    """Formats a `CsvFileKind` (or `None`) into its normalized display label."""
    return CSV_FILE_KIND_LABELS.get(file_kind, "Unrecognized")


def extract_raw_csv_uploads(
    uploaded_files: Sequence[Any] | None,
) -> tuple[RawCsvUpload, ...]:
    """Converts transient Streamlit upload objects into sanitized `RawCsvUpload` items."""
    if not uploaded_files:
        return ()
    extracted: list[RawCsvUpload] = []
    for item in uploaded_files:
        raw_name = str(getattr(item, "name", "") or "")
        safe_name = sanitize_upload_filename(raw_name)
        getvalue = getattr(item, "getvalue", None)
        if callable(getvalue):
            raw_bytes = getvalue()
        else:
            raw_bytes = item.read()
        if isinstance(raw_bytes, str):
            content = raw_bytes.encode("utf-8")
        else:
            content = bytes(raw_bytes)
        extracted.append(RawCsvUpload(filename=safe_name, content=content))
    return tuple(extracted)


def compute_upload_input_signature(
    uploads: Sequence[RawCsvUpload],
    selected_window: DateWindow | None,
) -> str:
    """Computes a deterministic SHA-256 signature over uploaded file hashes and PT window."""
    file_hashes = sorted(compute_file_sha256(u.content) for u in uploads)
    window_part = (
        f"{selected_window.start_date.isoformat()}..{selected_window.end_date.isoformat()}"
        if selected_window is not None
        else "auto"
    )
    canonical = f"v1|n={len(file_hashes)}|w={window_part}|h={'|'.join(file_hashes)}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def clear_stale_samsara_derived_state(
    session_state: MutableMapping[str, Any],
) -> bool:
    """Purges all derived `samsara_*` review/decision/ack keys from `session_state`."""
    removed_any = False
    for key in SAMSARA_DERIVED_STATE_KEYS:
        if key in session_state:
            del session_state[key]
            removed_any = True
    dynamic_keys = [
        str(k)
        for k in list(session_state.keys())
        if any(str(k).startswith(prefix) for prefix in SAMSARA_DERIVED_STATE_PREFIXES)
    ]
    for key in dynamic_keys:
        if key in session_state:
            del session_state[key]
            removed_any = True
    return removed_any


def sync_upload_signature_and_clear_stale_state(
    session_state: MutableMapping[str, Any],
    signature: str,
) -> bool:
    """Updates `samsara_upload_signature` and clears stale derived state on any change."""
    prev_sig = session_state.get(SAMSARA_UPLOAD_SIGNATURE_KEY)
    if prev_sig != signature:
        clear_stale_samsara_derived_state(session_state)
        session_state[SAMSARA_UPLOAD_SIGNATURE_KEY] = signature
        return prev_sig is not None
    return False


def load_samsara_import_proposal(
    uploads: Sequence[RawCsvUpload],
    *,
    auth_context: AuthContext | None,
    selected_window: DateWindow | None = None,
    identity_decisions: Sequence[IdentityDecision] = (),
    shift_match_decisions: Sequence[ShiftMatchDecision] = (),
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> ImportProposal:
    """Loads a strictly read-only `ImportProposal` via `src.samsara_preview`.

    Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
    """
    ctx = require_explicit_manager(auth_context)
    runner = async_runner if async_runner is not None else run_async
    result: ImportProposal = runner(
        resolve_import_proposal(
            uploads,
            auth_context=ctx,
            selected_window=selected_window,
            identity_decisions=tuple(identity_decisions),
            shift_match_decisions=tuple(shift_match_decisions),
            session_factory=session_factory,
        )
    )
    return result


def load_samsara_import_preview(
    uploads: Sequence[RawCsvUpload],
    *,
    auth_context: AuthContext | None,
    selected_window: DateWindow | None = None,
    identity_decisions: Sequence[IdentityDecision] = (),
    shift_match_decisions: Sequence[ShiftMatchDecision] = (),
    as_of_date: date | None = None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> SamsaraImportPreviewBundle:
    """Loads the full read-only `SamsaraImportPreviewBundle` via `src.samsara_preview`.

    Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
    """
    ctx = require_explicit_manager(auth_context)
    runner = async_runner if async_runner is not None else run_async
    bundle: SamsaraImportPreviewBundle = runner(
        build_samsara_import_preview(
            uploads,
            auth_context=ctx,
            selected_window=selected_window,
            identity_decisions=tuple(identity_decisions),
            shift_match_decisions=tuple(shift_match_decisions),
            as_of_date=as_of_date,
            session_factory=session_factory,
        )
    )
    return bundle


def submit_samsara_import(
    uploads: Sequence[RawCsvUpload],
    *,
    preview_result: ImportPreviewResult,
    explicitly_acknowledged: bool,
    acknowledged_yellow_issue_ids: Sequence[str] = (),
    auth_context: AuthContext | None,
    selected_window: DateWindow | None = None,
    identity_decisions: Sequence[IdentityDecision] = (),
    shift_match_decisions: Sequence[ShiftMatchDecision] = (),
    as_of_date: date | None = None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
    on_commit_success: Callable[[SamsaraImportCommitResult], None] | None = None,
    db_degraded: bool = False,
) -> SamsaraImportCommitResult:
    """Submits a reviewed Samsara CSV import through `src.samsara_import_service.commit_samsara_import`.

    Enforces `require_explicit_manager(auth_context)` and degraded-DB refusal BEFORE ANY SQL.
    All RED-blocking, YELLOW-consent, and stale-preview rules are enforced server-side.
    """
    ctx = require_explicit_manager(auth_context)
    if db_degraded:
        raise RuntimeError(
            "Database connection is currently degraded; Samsara import commit is disabled."
        )
    acknowledgement = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=preview_result.preview_fingerprint,
        explicitly_acknowledged=bool(explicitly_acknowledged),
        acknowledged_yellow_issue_ids=tuple(acknowledged_yellow_issue_ids),
    )
    runner = async_runner if async_runner is not None else run_async
    result: SamsaraImportCommitResult = runner(
        commit_samsara_import(
            uploads,
            acknowledgement=acknowledgement,
            auth_context=ctx,
            selected_window=selected_window,
            identity_decisions=tuple(identity_decisions),
            shift_match_decisions=tuple(shift_match_decisions),
            as_of_date=as_of_date,
            session_factory=session_factory,
            on_commit_success=on_commit_success,
        )
    )
    return result


def build_detected_upload_summaries(
    proposal: ImportProposal,
) -> tuple[DetectedUploadFileSummary, ...]:
    """Builds sanitized file-detection summaries from a resolved `ImportProposal`."""
    summaries: list[DetectedUploadFileSummary] = []
    for parsed_file in proposal.parsed_bundle.files:
        summaries.append(
            DetectedUploadFileSummary(
                filename=sanitize_upload_filename(parsed_file.filename),
                file_kind=parsed_file.file_kind,
                file_kind_label=format_csv_file_kind(parsed_file.file_kind),
                row_count=parsed_file.row_count,
                sha256=parsed_file.sha256,
                has_red_issues=parsed_file.has_red_issues,
            )
        )
    return tuple(summaries)


def build_uploaded_files_summary_df(
    detected_files: Sequence[DetectedUploadFileSummary],
) -> pd.DataFrame:
    """Builds the tabular display of detected uploaded CSV files."""
    rows: list[dict[str, Any]] = []
    for item in detected_files:
        if item.file_kind is None:
            status = "Unrecognized"
        elif item.has_red_issues:
            status = "Issues Found"
        else:
            status = "Detected"
        rows.append(
            {
                "File": item.filename,
                "Detected Type": item.file_kind_label,
                "Rows": item.row_count,
                "SHA-256": item.sha256,
                "Status": status,
            }
        )
    return pd.DataFrame(
        rows,
        columns=["File", "Detected Type", "Rows", "SHA-256", "Status"],
    )


def _is_candidate_actionable(
    cand: IdentityCandidate,
    proposal: ImportProposal,
    existing_decisions: Mapping[str, IdentityDecision],
) -> bool:
    skey = cand.source_identity_key
    if skey in existing_decisions:
        return True
    if cand.is_ambiguous:
        return True
    resolved_map = proposal.resolved_identities_by_source_key
    skipped_set = proposal.identity_classification.skipped_source_keys
    return skey not in resolved_map and skey not in skipped_set


def _render_identity_resolution_section(
    proposal: ImportProposal,
    *,
    existing_decisions: Mapping[str, IdentityDecision],
    db_degraded: bool,
) -> tuple[dict[str, IdentityDecision], int, int, int]:
    """Renders explicit Map / Archived / Skip controls keyed by `source_identity_key`."""
    candidates = proposal.identity_classification.candidates
    resolved_map = proposal.resolved_identities_by_source_key
    skipped_set = proposal.identity_classification.skipped_source_keys

    actionable: list[IdentityCandidate] = []
    auto_resolved_count = 0
    auto_skipped_count = 0
    for cand in candidates:
        if _is_candidate_actionable(cand, proposal, existing_decisions):
            actionable.append(cand)
        elif cand.source_identity_key in resolved_map:
            auto_resolved_count += 1
        elif cand.source_identity_key in skipped_set:
            auto_skipped_count += 1

    incomplete_duty_count = sum(
        1 for sh in proposal.in_window_shift_rows if sh.duty_record_incomplete
    )

    st.subheader("👤 Driver Identity Resolution")
    st.caption(
        f"Auto-resolved active/saved matches: {auto_resolved_count} · "
        f"Zero-shift auto-skipped (no action needed): {auto_skipped_count} · "
        f"Requiring review: {len(actionable)}"
    )
    if incomplete_duty_count > 0:
        st.caption(
            f"ℹ️ {incomplete_duty_count} shift(s) have incomplete duty logs "
            "(Duty log incomplete) — drive and break metrics are preserved with "
            "zero manager action required."
        )

    active_roster_names = list(proposal.reference_state.active_scheduler_names)
    archived_refs = list(proposal.reference_state.archived_drivers)
    archived_by_id = {a.archived_driver_id: a for a in archived_refs}
    archive_target_options: list[int | None] = [
        None,
        *(a.archived_driver_id for a in archived_refs),
    ]

    new_decisions: dict[str, IdentityDecision] = {}
    if not actionable:
        st.info("All uploaded drivers are resolved or automatically skipped.")
        return (
            new_decisions,
            auto_resolved_count,
            auto_skipped_count,
            incomplete_duty_count,
        )

    for cand in actionable:
        skey = cand.source_identity_key
        token = identity_widget_key_token(skey)
        existing = existing_decisions.get(skey)

        default_action_val = (
            existing.action.value if existing is not None else "unresolved"
        )
        action_index = (
            IDENTITY_ACTION_OPTIONS.index(default_action_val)
            if default_action_val in IDENTITY_ACTION_OPTIONS
            else 0
        )

        status_badge = (
            f" · {cand.source_driver_status}" if cand.source_driver_status else ""
        )
        id_badge = (
            f" · ID `{cand.external_samsara_id}`" if cand.external_samsara_id else ""
        )
        ambig_badge = " · ⚠️ Ambiguous match" if cand.is_ambiguous else ""
        st.markdown(
            f"**{cand.source_driver_name}** ({cand.shift_count} shift(s)"
            f"{status_badge}{id_badge}{ambig_badge})"
        )
        if cand.reason:
            st.caption(cand.reason)

        col_action, col_detail = st.columns([1.2, 2.0])
        with col_action:
            chosen_action = str(
                st.selectbox(
                    f"Action for {cand.source_driver_name}",
                    options=list(IDENTITY_ACTION_OPTIONS),
                    index=action_index,
                    format_func=lambda v: IDENTITY_ACTION_LABELS.get(str(v), str(v)),
                    key=f"samsara_identity_action_{token}",
                    disabled=db_degraded,
                )
            )

        with col_detail:
            if chosen_action == IdentityResolutionAction.MAP.value:
                if not active_roster_names:
                    st.warning("No active roster drivers are available for mapping.")
                else:
                    default_target_idx = 0
                    if (
                        existing is not None
                        and existing.target_scheduler_driver_name in active_roster_names
                    ):
                        default_target_idx = active_roster_names.index(
                            existing.target_scheduler_driver_name
                        )
                    target_name = str(
                        st.selectbox(
                            f"Active Driver for {cand.source_driver_name}",
                            options=active_roster_names,
                            index=default_target_idx,
                            key=f"samsara_identity_target_{token}",
                            disabled=db_degraded,
                        )
                    )
                    new_decisions[skey] = IdentityDecision(
                        source_identity_key=skey,
                        action=IdentityResolutionAction.MAP,
                        target_scheduler_driver_name=target_name,
                        external_samsara_id=cand.external_samsara_id,
                    )
            elif chosen_action == IdentityResolutionAction.ARCHIVE.value:
                default_arch_idx = 0
                if (
                    existing is not None
                    and existing.archived_driver_id in archive_target_options
                ):
                    default_arch_idx = archive_target_options.index(
                        existing.archived_driver_id
                    )
                selected_arch_id = st.selectbox(
                    f"Archived Profile for {cand.source_driver_name}",
                    options=archive_target_options,
                    index=default_arch_idx,
                    format_func=lambda aid: (
                        "Create new archived performance-only profile"
                        if aid is None
                        else f"Archived #{aid} · {archived_by_id[aid].display_label}"
                    ),
                    key=f"samsara_identity_archive_target_{token}",
                    disabled=db_degraded,
                )
                if selected_arch_id is None:
                    default_label = (
                        existing.archived_display_label
                        if existing is not None and existing.archived_display_label
                        else cand.source_driver_name
                    )
                    raw_label = str(
                        st.text_input(
                            f"Archived Display Label for {cand.source_driver_name}",
                            value=default_label,
                            key=f"samsara_identity_archive_label_{token}",
                            disabled=db_degraded,
                        )
                    ).strip()
                    label_to_use = raw_label or cand.source_driver_name
                    new_decisions[skey] = IdentityDecision(
                        source_identity_key=skey,
                        action=IdentityResolutionAction.ARCHIVE,
                        archived_display_label=label_to_use,
                        external_samsara_id=cand.external_samsara_id,
                    )
                else:
                    new_decisions[skey] = IdentityDecision(
                        source_identity_key=skey,
                        action=IdentityResolutionAction.ARCHIVE,
                        archived_driver_id=int(selected_arch_id),
                        external_samsara_id=cand.external_samsara_id,
                    )
            elif chosen_action == IdentityResolutionAction.SKIP.value:
                st.caption("Shifts and summaries for this driver will be skipped.")
                new_decisions[skey] = IdentityDecision(
                    source_identity_key=skey,
                    action=IdentityResolutionAction.SKIP,
                    external_samsara_id=cand.external_samsara_id,
                )

    return (
        new_decisions,
        auto_resolved_count,
        auto_skipped_count,
        incomplete_duty_count,
    )


def _format_exact_hms(seconds: int) -> str:
    hours, rem = divmod(int(seconds), 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _format_shift_diff_value(field_name: str, value: object) -> str:
    if value is None:
        return "—"
    if field_name in _DURATION_DIFF_FIELDS and isinstance(value, int):
        return _format_exact_hms(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if field_name == "displayed_speeding_pct":
        return f"{value}%"
    return str(value)


def _display_issue_filename(raw_filename: str) -> str:
    if raw_filename in _SENTINEL_FILENAMES:
        return raw_filename
    return sanitize_upload_filename(raw_filename)


def _to_preview_issue_display_row(issue: PreviewIssue) -> PreviewIssueDisplayRow:
    source_label = (
        format_csv_file_kind(issue.source) if issue.source is not None else "Batch"
    )
    return PreviewIssueDisplayRow(
        issue_id=issue.issue_id,
        severity=issue.severity,
        severity_label=format_preview_severity(issue.severity),
        code=issue.code,
        filename=_display_issue_filename(issue.filename),
        physical_row=issue.physical_row,
        field_name=issue.field_name or "—",
        driver_or_shift_alias=issue.driver_or_shift_alias or "—",
        reason=issue.reason,
        expected_value=issue.expected_value or "—",
        computed_value=issue.computed_value or "—",
        delta_value=issue.delta_value or "—",
        unit=issue.unit or "—",
        source_label=source_label,
        remedy=issue.remedy or "—",
    )


def build_samsara_preview_display_model(
    bundle: SamsaraImportPreviewBundle,
) -> SamsaraPreviewDisplayModel:
    """Builds a pure, sanitized three-tier preview display model from `SamsaraImportPreviewBundle`."""
    preview = bundle.preview
    reconciled = bundle.reconciled
    proposal = reconciled.proposal

    red_rows = tuple(
        _to_preview_issue_display_row(i)
        for i in preview.issues
        if i.severity is PreviewSeverity.RED
    )
    yellow_rows = tuple(
        _to_preview_issue_display_row(i)
        for i in preview.issues
        if i.severity is PreviewSeverity.YELLOW
    )
    generic_yellow_rows = tuple(
        r for r in yellow_rows if r.code not in CROSS_CHECK_ISSUE_CODES
    )
    cross_check_driving_rows = tuple(
        r for r in yellow_rows if r.code == ISSUE_CODE_SAMSARA_ON_ABSENCE
    )
    cross_check_missing_rows = tuple(
        r for r in yellow_rows if r.code == ISSUE_CODE_SCHEDULED_MISSING_SAMSARA
    )
    cross_check_flagged_drivers = tuple(
        sorted(
            {
                r.driver_or_shift_alias
                for r in (*cross_check_driving_rows, *cross_check_missing_rows)
                if r.driver_or_shift_alias and r.driver_or_shift_alias != "—"
            }
        )
    )
    green_blue_rows = tuple(
        _to_preview_issue_display_row(i)
        for i in preview.issues
        if i.severity is PreviewSeverity.GREEN_BLUE
    )

    highest = preview.highest_severity
    highest_label = format_preview_severity(highest)
    is_blocked = preview.is_blocked
    requires_yellow_ack = preview.requires_yellow_ack
    is_noop = reconciled.is_noop

    if is_blocked:
        if preview.yellow_count > 0:
            status_headline = (
                f"{highest_label} — Blocked ({preview.red_count} Red, "
                f"{preview.yellow_count} Yellow, {preview.green_blue_count} Green / Blue)"
            )
            action_guidance = (
                "Progress is blocked until all Red issues are resolved. "
                "Yellow warnings remain and will still require review and explicit "
                "acknowledgement after Red issues are cleared."
            )
        else:
            status_headline = (
                f"{highest_label} — Blocked ({preview.red_count} Red, "
                f"{preview.green_blue_count} Green / Blue)"
            )
            action_guidance = (
                "Progress is blocked until all Red issues are resolved. "
                "Follow the corrective remedy steps below and re-preview."
            )
    elif requires_yellow_ack:
        status_headline = (
            f"{highest_label} ({preview.yellow_count} Yellow, "
            f"{preview.green_blue_count} Green / Blue)"
        )
        action_guidance = (
            "No blocking Red errors remain. Review every Yellow discrepancy, "
            "Before -> After historical shift modification, and speed coverage notice "
            "below; explicit acknowledgement will be required before committing."
        )
    else:
        status_headline = (
            f"{highest_label} ({preview.green_blue_count} Automatic Notice(s))"
            if preview.green_blue_count > 0
            else f"{highest_label} (No Issues)"
        )
        if is_noop:
            action_guidance = (
                "All uploaded shifts match existing records (no-op); no new shifts "
                "or ranking snapshot will be written."
            )
        else:
            action_guidance = (
                "All checks passed automatically with zero Red or Yellow items. "
                "No extra confirmation or manual resolution is required."
            )

    # Before -> After historical shift diffs (`operation == UPDATE`)
    before_after_rows: list[ShiftBeforeAfterDisplayRow] = []
    for diff in preview.shift_diffs:
        if (
            diff.operation is not ShiftDiffOperation.UPDATE
            or diff.before is None
            or diff.after is None
        ):
            continue
        drv_label = (
            diff.driver_identity.display_label
            if diff.driver_identity is not None
            else diff.before.driver_identity.display_label
        )
        for fname in diff.changed_fields:
            b_val = _format_shift_diff_value(fname, getattr(diff.before, fname))
            a_val = _format_shift_diff_value(fname, getattr(diff.after, fname))
            before_after_rows.append(
                ShiftBeforeAfterDisplayRow(
                    driver_label=drv_label,
                    shift_date=diff.shift_date,
                    logical_shift_key=diff.logical_shift_key,
                    field_name=fname,
                    before_value=b_val,
                    after_value=a_val,
                    change_summary=f"{fname}: {b_val} -> {a_val}",
                )
            )

    # Driver validation & speed coverage summary
    safety_by_key = reconciled.driver_safety_by_key
    label_by_key: dict[str, str] = {}
    kind_by_key: dict[str, DriverIdentityKind] = {}
    for sh in reconciled.accepted_shifts_in_window:
        ident = sh.driver_identity
        label_by_key.setdefault(ident.canonical_key, ident.display_label)
        kind_by_key.setdefault(ident.canonical_key, ident.kind)

    def _speed_coverage_for_key(
        canonical_key: str | None,
        *,
        is_skipped: bool,
        bridge_eligible: bool,
    ) -> str:
        if is_skipped:
            return "Skipped"
        safety = safety_by_key.get(canonical_key) if canonical_key is not None else None
        if safety is not None:
            if (
                safety.provenance is SpeedingProvenance.EXACT_SHIFT
                and safety.pooled_speeding_pct is not None
            ):
                return f"{SPEEDING_EXACT_LABEL} ({safety.pooled_speeding_pct:.2f}%)"
            if (
                safety.provenance is SpeedingProvenance.VALIDATED_CSV1_BRIDGE
                and safety.pooled_speeding_pct is not None
            ):
                return f"{SPEEDING_BRIDGE_LABEL} ({safety.pooled_speeding_pct:.2f}%)"
            return SPEEDING_UNAVAILABLE_LABEL
        if bridge_eligible:
            return SPEEDING_BRIDGE_LABEL
        return "No accepted shifts"

    driver_val_rows: list[DriverValidationDisplayRow] = []
    seen_canonical_keys: set[str] = set()
    for status in preview.driver_validations:
        resolved = status.resolved_identity
        c_key = resolved.canonical_key if resolved is not None else None
        if c_key is not None:
            seen_canonical_keys.add(c_key)
        if status.validation_result is SummaryValidationResult.SKIPPED:
            resolved_label = "Skipped"
        elif resolved is None:
            resolved_label = "Unresolved"
        else:
            kind_tag = (
                "Active"
                if resolved.kind is DriverIdentityKind.SCHEDULER
                else "Archived"
            )
            resolved_label = f"{resolved.display_label} ({kind_tag})"
        driver_val_rows.append(
            DriverValidationDisplayRow(
                source_identity_key=status.source_identity_key,
                driver_label=status.driver_label,
                resolved_label=resolved_label,
                validation_result=status.validation_result,
                validation_label=format_validation_status(status.validation_result),
                speed_bridge_eligible=status.speed_bridge_eligible,
                speed_coverage_label=_speed_coverage_for_key(
                    c_key,
                    is_skipped=status.validation_result
                    is SummaryValidationResult.SKIPPED,
                    bridge_eligible=status.speed_bridge_eligible,
                ),
                reasons="; ".join(status.reasons) if status.reasons else "—",
            )
        )

    # Also surface speed coverage for shift-only drivers not present in CSV 1
    for c_key in sorted(safety_by_key.keys()):
        if c_key in seen_canonical_keys:
            continue
        drv_label = label_by_key.get(c_key, c_key)
        kind_tag = (
            "Archived"
            if kind_by_key.get(c_key) is DriverIdentityKind.ARCHIVED
            else "Active"
        )
        driver_val_rows.append(
            DriverValidationDisplayRow(
                source_identity_key=c_key,
                driver_label=drv_label,
                resolved_label=f"{drv_label} ({kind_tag})",
                validation_result=SummaryValidationResult.UNVALIDATED,
                validation_label=format_validation_status(
                    SummaryValidationResult.UNVALIDATED
                ),
                speed_bridge_eligible=False,
                speed_coverage_label=_speed_coverage_for_key(
                    c_key, is_skipped=False, bridge_eligible=False
                ),
                reasons="No CSV 1 summary row uploaded.",
            )
        )

    hub_rows = tuple(
        HubSummaryDisplayRow(
            metric_name=h.metric_name,
            value_text=h.value_text,
            unit=h.unit or "—",
            validation_result=h.validation_result,
            validation_label=format_validation_status(h.validation_result),
            validation_delta=(
                str(h.validation_delta) if h.validation_delta is not None else "—"
            ),
            basis_note=h.basis_note or "—",
        )
        for h in preview.hub_summaries
    )

    ranking_rows: list[RankingImpactDisplayRow] = []
    for entry in preview.ranking_impact:
        mode_label = "Legacy" if entry.mode == "legacy" else "Scorecard"
        b_rk, a_rk = entry.before_rank, entry.after_rank
        rank_delta = (b_rk - a_rk) if b_rk is not None and a_rk is not None else None
        rank_transition = (
            f"#{b_rk if b_rk is not None else '—'} -> "
            f"#{a_rk if a_rk is not None else '—'}"
        )
        b_sc, a_sc = entry.before_score, entry.after_score
        score_delta = (
            round(a_sc - b_sc, 4) if b_sc is not None and a_sc is not None else None
        )
        score_transition = (
            f"{f'{b_sc:.2f}' if b_sc is not None else '—'} -> "
            f"{f'{a_sc:.2f}' if a_sc is not None else '—'}"
        )
        b_tr, a_tr = entry.before_tier, entry.after_tier
        tier_transition = (
            f"{f'Tier {b_tr}' if b_tr is not None else '—'} -> "
            f"{f'Tier {a_tr}' if a_tr is not None else '—'}"
        )
        changed = (
            b_rk != a_rk
            or (score_delta is not None and abs(score_delta) > 1e-6)
            or b_tr != a_tr
        )
        ranking_rows.append(
            RankingImpactDisplayRow(
                driver_name=entry.driver_name,
                shift_type=entry.shift_type,
                mode=entry.mode,
                mode_label=mode_label,
                before_rank=b_rk,
                after_rank=a_rk,
                rank_delta=rank_delta,
                rank_transition=rank_transition,
                before_score=b_sc,
                after_score=a_sc,
                score_delta=score_delta,
                score_transition=score_transition,
                before_tier=b_tr,
                after_tier=a_tr,
                tier_transition=tier_transition,
                changed=changed,
            )
        )

    incomplete_duty_count = sum(
        1 for sh in proposal.in_window_shift_rows if sh.duty_record_incomplete
    )

    return SamsaraPreviewDisplayModel(
        highest_severity=highest,
        highest_severity_label=highest_label,
        status_headline=status_headline,
        action_guidance=action_guidance,
        is_blocked=is_blocked,
        requires_yellow_ack=requires_yellow_ack,
        is_noop=is_noop,
        red_count=preview.red_count,
        yellow_count=preview.yellow_count,
        green_blue_count=preview.green_blue_count,
        insert_count=proposal.shift_match.insert_count,
        update_count=proposal.shift_match.update_count,
        unchanged_count=proposal.shift_match.unchanged_count,
        skipped_count=proposal.shift_match.skipped_count,
        incomplete_duty_count=incomplete_duty_count,
        preview_fingerprint=preview.preview_fingerprint,
        source_digest=preview.source_digest,
        covered_window=preview.covered_window,
        ranking_window=bundle.ranking_window,
        red_issues=red_rows,
        yellow_issues=yellow_rows,
        green_blue_issues=green_blue_rows,
        shift_before_after_rows=tuple(before_after_rows),
        driver_validation_rows=tuple(driver_val_rows),
        hub_summary_rows=hub_rows,
        ranking_impact_rows=tuple(ranking_rows),
        generic_yellow_issues=generic_yellow_rows,
        cross_check_driving_on_absence_issues=cross_check_driving_rows,
        cross_check_missing_samsara_issues=cross_check_missing_rows,
        cross_check_flagged_drivers=cross_check_flagged_drivers,
    )


def build_preview_issues_df(
    rows: Sequence[PreviewIssueDisplayRow],
) -> pd.DataFrame:
    """Builds a structured DataFrame of categorized three-tier preview issues."""
    records = [
        {
            "Severity": r.severity_label,
            "File": r.filename,
            "Row": str(r.physical_row) if r.physical_row is not None else "—",
            "Field": r.field_name,
            "Driver / Shift": r.driver_or_shift_alias,
            "Source": r.source_label,
            "Reason": r.reason,
            "Expected": r.expected_value,
            "Computed": r.computed_value,
            "Delta": r.delta_value,
            "Unit": r.unit,
            "Remedy": r.remedy,
        }
        for r in rows
    ]
    return pd.DataFrame(
        records,
        columns=[
            "Severity",
            "File",
            "Row",
            "Field",
            "Driver / Shift",
            "Source",
            "Reason",
            "Expected",
            "Computed",
            "Delta",
            "Unit",
            "Remedy",
        ],
    )


def build_cross_check_issues_df(
    rows: Sequence[PreviewIssueDisplayRow],
) -> pd.DataFrame:
    """Builds a sanitized DataFrame for grouped Schedule & Call-Out Cross-Check warnings."""
    records = [
        {
            "Driver": r.driver_or_shift_alias,
            "Shift Date (PT)": r.delta_value,
            "Attendance / Schedule": r.expected_value,
            "Samsara Activity": r.computed_value,
            "Details": r.reason,
            "Remedy": r.remedy,
        }
        for r in rows
    ]
    return pd.DataFrame(
        records,
        columns=[
            "Driver",
            "Shift Date (PT)",
            "Attendance / Schedule",
            "Samsara Activity",
            "Details",
            "Remedy",
        ],
    )


def build_shift_before_after_df(
    rows: Sequence[ShiftBeforeAfterDisplayRow],
) -> pd.DataFrame:
    """Builds a structured Before -> After DataFrame for historical CSV 2 modifications."""
    records = [
        {
            "Driver": r.driver_label,
            "Shift Date (PT)": r.shift_date.isoformat(),
            "Field": r.field_name,
            "Before": r.before_value,
            "After": r.after_value,
            "Change": r.change_summary,
        }
        for r in rows
    ]
    return pd.DataFrame(
        records,
        columns=["Driver", "Shift Date (PT)", "Field", "Before", "After", "Change"],
    )


def build_driver_validation_df(
    rows: Sequence[DriverValidationDisplayRow],
) -> pd.DataFrame:
    """Builds the per-driver validation and speed-coverage summary DataFrame."""
    records = [
        {
            "Driver": r.driver_label,
            "Resolved Identity": r.resolved_label,
            "Validation": r.validation_label,
            "Speed Bridge Usable": "Yes" if r.speed_bridge_eligible else "No",
            "Speed Coverage": r.speed_coverage_label,
            "Details": r.reasons,
        }
        for r in rows
    ]
    return pd.DataFrame(
        records,
        columns=[
            "Driver",
            "Resolved Identity",
            "Validation",
            "Speed Bridge Usable",
            "Speed Coverage",
            "Details",
        ],
    )


def build_hub_reconciliation_df(
    rows: Sequence[HubSummaryDisplayRow],
) -> pd.DataFrame:
    """Builds the CSV 3 hub reconciliation summary DataFrame."""
    records = [
        {
            "Metric": r.metric_name,
            "Reported Value": r.value_text,
            "Unit": r.unit,
            "Validation": r.validation_label,
            "Delta": r.validation_delta,
            "Basis / Note": r.basis_note,
        }
        for r in rows
    ]
    return pd.DataFrame(
        records,
        columns=[
            "Metric",
            "Reported Value",
            "Unit",
            "Validation",
            "Delta",
            "Basis / Note",
        ],
    )


def build_ranking_impact_df(
    rows: Sequence[RankingImpactDisplayRow],
) -> pd.DataFrame:
    """Builds the structured Before -> After ranking impact DataFrame (`legacy` & `scorecard`)."""
    records = [
        {
            "Driver": r.driver_name,
            "Shift": r.shift_type,
            "Mode": r.mode_label,
            "Rank": r.rank_transition,
            "Rank Delta": (
                f"{r.rank_delta:+d}"
                if r.rank_delta is not None and r.rank_delta != 0
                else ("0" if r.rank_delta == 0 else "—")
            ),
            "Score": r.score_transition,
            "Score Delta": (
                f"{r.score_delta:+.2f}" if r.score_delta is not None else "—"
            ),
            "Tier": r.tier_transition,
        }
        for r in rows
    ]
    return pd.DataFrame(
        records,
        columns=[
            "Driver",
            "Shift",
            "Mode",
            "Rank",
            "Rank Delta",
            "Score",
            "Score Delta",
            "Tier",
        ],
    )


def _render_shift_match_resolution_section(
    proposal: ImportProposal,
    *,
    existing_decisions: Mapping[str, ShiftMatchDecision],
    db_degraded: bool,
) -> dict[str, ShiftMatchDecision]:
    """Renders interactive `ShiftMatchDecision` controls for ambiguous/anchor-changed rows."""
    shift_issues_by_row_key: dict[str, PreviewIssue] = {}
    for issue in proposal.shift_match.issues:
        if issue.code in SHIFT_MATCH_ISSUE_CODES and issue.physical_row is not None:
            row_key = f"{issue.filename}:{issue.physical_row}"
            shift_issues_by_row_key.setdefault(row_key, issue)

    actionable_row_keys = sorted(
        set(shift_issues_by_row_key.keys()) | set(existing_decisions.keys())
    )
    if not actionable_row_keys:
        return {}

    parsed_row_by_key: dict[str, ParsedShiftRow] = {
        f"{sh.source_filename}:{sh.physical_row}": sh
        for sh in proposal.in_window_shift_rows
    }

    st.subheader("🔀 Shift Match Resolution")
    st.caption(
        "Resolve overlapping, ambiguous, or anchor-changed shift rows by selecting "
        "an existing shift to update or inserting the row as a new shift."
    )

    new_decisions: dict[str, ShiftMatchDecision] = {}
    for row_key in actionable_row_keys:
        parsed_sh = parsed_row_by_key.get(row_key)
        row_issue = shift_issues_by_row_key.get(row_key)
        existing = existing_decisions.get(row_key)
        token = shift_match_widget_key_token(row_key)

        if parsed_sh is None and existing is None:
            continue

        resolved_ident = (
            proposal.resolved_identities_by_source_key.get(
                parsed_sh.source_identity_key
            )
            if parsed_sh is not None
            else None
        )
        candidate_shifts = []
        if resolved_ident is not None and parsed_sh is not None:
            same_day = [
                ex
                for ex in proposal.reference_state.existing_shifts
                if ex.driver_identity.canonical_key == resolved_ident.canonical_key
                and ex.shift_date == parsed_sh.shift_date
            ]
            candidate_shifts = same_day or [
                ex
                for ex in proposal.reference_state.existing_shifts
                if ex.driver_identity.canonical_key == resolved_ident.canonical_key
            ]
        candidate_by_key = {ex.natural_shift_key: ex for ex in candidate_shifts}
        target_keys = sorted(candidate_by_key.keys())

        driver_label = (
            resolved_ident.display_label
            if resolved_ident is not None
            else (
                row_issue.driver_or_shift_alias
                if row_issue is not None and row_issue.driver_or_shift_alias
                else row_key
            )
        )
        date_text = (
            parsed_sh.shift_date.isoformat() if parsed_sh is not None else "unknown"
        )
        st.markdown(f"**{driver_label}** · `{row_key}` (Shift date: {date_text})")
        if row_issue is not None:
            st.caption(row_issue.reason)

        default_action = existing.action if existing is not None else "unresolved"
        action_index = (
            SHIFT_MATCH_ACTION_OPTIONS.index(default_action)
            if default_action in SHIFT_MATCH_ACTION_OPTIONS
            else 0
        )

        col_action, col_target = st.columns([1.2, 2.0])
        with col_action:
            chosen_action = str(
                st.selectbox(
                    f"Shift match action for {row_key}",
                    options=list(SHIFT_MATCH_ACTION_OPTIONS),
                    index=action_index,
                    format_func=lambda v: SHIFT_MATCH_ACTION_LABELS.get(str(v), str(v)),
                    key=f"samsara_shift_match_action_{token}",
                    disabled=db_degraded,
                )
            )
        with col_target:
            if chosen_action == "match_existing":
                if not target_keys:
                    st.warning(
                        "No existing shifts for this driver are available to match."
                    )
                else:
                    default_target_idx = 0
                    if (
                        existing is not None
                        and existing.target_logical_shift_key in target_keys
                    ):
                        default_target_idx = target_keys.index(
                            existing.target_logical_shift_key
                        )
                    target_labels = {
                        k: (
                            f"{ex.shift_date.isoformat()} · "
                            f"Drive {format_seconds_hm(ex.driving_seconds)} · "
                            f"{ex.samsara_shift_id or k}"
                        )
                        for k, ex in candidate_by_key.items()
                    }
                    target_key = str(
                        st.selectbox(
                            f"Existing shift target for {row_key}",
                            options=target_keys,
                            index=default_target_idx,
                            format_func=target_labels.__getitem__,
                            key=f"samsara_shift_match_target_{token}",
                            disabled=db_degraded,
                        )
                    )
                    new_decisions[row_key] = ShiftMatchDecision(
                        incoming_row_key=row_key,
                        action="match_existing",
                        target_logical_shift_key=target_key,
                    )
            elif chosen_action == "insert_new":
                st.caption("Row will be inserted as a new shift record.")
                new_decisions[row_key] = ShiftMatchDecision(
                    incoming_row_key=row_key,
                    action="insert_new",
                    target_logical_shift_key=None,
                )

    return new_decisions


def _queue_cross_check_navigation(
    session_map: MutableMapping[str, Any],
    *,
    subview: str,
    driver_name: str,
    window: DateWindow | None,
    auth_context: AuthContext | None,
) -> bool:
    """Queues a validated Manager-only Tab 9 navigation target and triggers rerun."""
    from src.ui.performance_tab import (
        request_performance_navigation,
        resolve_scheduler_scorecard_driver_key,
    )

    canonical_key = resolve_scheduler_scorecard_driver_key(driver_name)
    if canonical_key is None:
        st.info("Unable to open performance view for this driver selection.")
        return False
    try:
        request_performance_navigation(
            session_map,
            subview=subview,
            driver_key=canonical_key,
            window=window,
            source="Samsara Imports & History",
            auth_context=auth_context,
        )
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to view Performance & Rankings."
        )
        return False
    except ValueError:
        st.info("Unable to open performance view for this driver selection.")
        return False
    st.success(f"Opened {subview} for **{driver_name}**.")
    st.rerun()
    return True


def _render_schedule_cross_check_section(
    display: SamsaraPreviewDisplayModel,
    *,
    auth_context: AuthContext | None = None,
    session_map: MutableMapping[str, Any] | None = None,
    db_degraded: bool = False,
) -> None:
    """Renders the dedicated grouped Schedule & Call-Out Cross-Check section (`D-015`)."""
    if not display.has_cross_check_issues:
        return

    st.markdown(f"### 📋 Schedule & Call-Out Cross-Check ({display.cross_check_count})")
    st.caption(
        "Read-only advisory cross-check against scheduled shifts, call-outs, and "
        "Approved PTO inside the covered window. Previewing or committing never "
        "auto-creates or modifies call-outs, tardies, exceptions, or schedule slots."
    )

    if display.cross_check_driving_on_absence_issues:
        st.markdown(
            "#### Samsara Shift on Called-Out / PTO Day "
            f"({len(display.cross_check_driving_on_absence_issues)})"
        )
        st.dataframe(
            build_cross_check_issues_df(display.cross_check_driving_on_absence_issues),
            width="stretch",
            hide_index=True,
        )

    if display.cross_check_missing_samsara_issues:
        st.markdown(
            "#### Scheduled Shift Missing Samsara Data "
            f"({len(display.cross_check_missing_samsara_issues)})"
        )
        st.dataframe(
            build_cross_check_issues_df(display.cross_check_missing_samsara_issues),
            width="stretch",
            hide_index=True,
        )

    if (
        not display.cross_check_flagged_drivers
        or auth_context is None
        or session_map is None
    ):
        return

    from src.ui.performance_tab import (
        SUBVIEW_DRIVER_SCORECARDS,
        SUBVIEW_PERFORMANCE_EXCEPTIONS,
    )

    st.markdown("#### Quick Follow-Up")
    show_per_driver = bool(
        st.checkbox(
            "Show 1-click shortcuts per flagged driver",
            value=False,
            key=SAMSARA_CROSSCHECK_PER_DRIVER_TOGGLE_KEY,
            disabled=db_degraded,
        )
    )

    if not show_per_driver:
        prior_sel = session_map.get(SAMSARA_CROSSCHECK_DRIVER_SELECT_KEY)
        if (
            prior_sel is not None
            and prior_sel not in display.cross_check_flagged_drivers
        ):
            session_map.pop(SAMSARA_CROSSCHECK_DRIVER_SELECT_KEY, None)
        col_drv, col_sc, col_ex = st.columns([2.0, 1.3, 1.4])
        with col_drv:
            selected_driver = str(
                st.selectbox(
                    "Flagged Driver",
                    options=list(display.cross_check_flagged_drivers),
                    key=SAMSARA_CROSSCHECK_DRIVER_SELECT_KEY,
                    disabled=db_degraded,
                )
            )
        with col_sc:
            if st.button(
                "📈 Open Driver Scorecard",
                key=SAMSARA_CROSSCHECK_SCORECARD_BTN_KEY,
                disabled=db_degraded,
            ):
                _queue_cross_check_navigation(
                    session_map,
                    subview=SUBVIEW_DRIVER_SCORECARDS,
                    driver_name=selected_driver,
                    window=display.covered_window,
                    auth_context=auth_context,
                )
        with col_ex:
            if st.button(
                "🚨 Open Performance Exceptions",
                key=SAMSARA_CROSSCHECK_EXCEPTIONS_BTN_KEY,
                disabled=db_degraded,
            ):
                _queue_cross_check_navigation(
                    session_map,
                    subview=SUBVIEW_PERFORMANCE_EXCEPTIONS,
                    driver_name=selected_driver,
                    window=display.covered_window,
                    auth_context=auth_context,
                )
        return

    for driver_name in display.cross_check_flagged_drivers:
        token = identity_widget_key_token(driver_name)
        col_name, col_sc, col_ex = st.columns([2.0, 1.3, 1.4])
        with col_name:
            st.markdown(f"**{driver_name}**")
        with col_sc:
            if st.button(
                f"📈 Scorecard ({driver_name})",
                key=f"samsara_crosscheck_drv_scorecard_{token}",
                disabled=db_degraded,
            ):
                _queue_cross_check_navigation(
                    session_map,
                    subview=SUBVIEW_DRIVER_SCORECARDS,
                    driver_name=driver_name,
                    window=display.covered_window,
                    auth_context=auth_context,
                )
        with col_ex:
            if st.button(
                f"🚨 Exceptions ({driver_name})",
                key=f"samsara_crosscheck_drv_exceptions_{token}",
                disabled=db_degraded,
            ):
                _queue_cross_check_navigation(
                    session_map,
                    subview=SUBVIEW_PERFORMANCE_EXCEPTIONS,
                    driver_name=driver_name,
                    window=display.covered_window,
                    auth_context=auth_context,
                )


def _render_three_tier_preview_section(
    display: SamsaraPreviewDisplayModel,
    *,
    auth_context: AuthContext | None = None,
    session_map: MutableMapping[str, Any] | None = None,
    db_degraded: bool = False,
) -> None:
    """Renders the full read-only Three-Tier Preview Contract (Row 33a + D-015)."""
    st.divider()
    st.subheader("🔍 Import Impact Preview (Read-Only)")

    # 1. Highest-severity status banner (text + icon + color)
    if display.is_blocked:
        st.error(f"**{display.status_headline}**\n\n{display.action_guidance}")
    elif display.requires_yellow_ack:
        st.warning(f"**{display.status_headline}**\n\n{display.action_guidance}")
    else:
        st.success(f"**{display.status_headline}**\n\n{display.action_guidance}")

    # Tier counts + shift change counts
    c_red, c_yellow, c_gb = st.columns(3)
    with c_red:
        st.metric(PREVIEW_SEVERITY_LABELS[PreviewSeverity.RED], display.red_count)
    with c_yellow:
        st.metric(PREVIEW_SEVERITY_LABELS[PreviewSeverity.YELLOW], display.yellow_count)
    with c_gb:
        st.metric(
            PREVIEW_SEVERITY_LABELS[PreviewSeverity.GREEN_BLUE],
            display.green_blue_count,
        )

    st.caption(
        f"Proposed shifts — Inserts: {display.insert_count} · "
        f"Updates: {display.update_count} · "
        f"Unchanged (skipped): {display.unchanged_count} · "
        f"Skipped drivers: {display.skipped_count} · "
        f"Duty log incomplete: {display.incomplete_duty_count} · "
        f"Preview fingerprint: `{display.preview_fingerprint[:16]}…`"
    )

    # 2. Categorized issue details (Red -> Yellow -> Green / Blue)
    if display.red_issues:
        st.markdown(
            f"### {PREVIEW_SEVERITY_LABELS[PreviewSeverity.RED]} ({display.red_count})"
        )
        st.dataframe(
            build_preview_issues_df(display.red_issues),
            width="stretch",
            hide_index=True,
        )

    if display.yellow_issues:
        st.markdown(
            f"### {PREVIEW_SEVERITY_LABELS[PreviewSeverity.YELLOW]} ({display.yellow_count})"
        )
        if display.generic_yellow_issues:
            if display.has_cross_check_issues:
                st.caption(
                    f"Showing {len(display.generic_yellow_issues)} CSV / shift "
                    f"reconciliation warning(s) below; {display.cross_check_count} "
                    "Schedule & Call-Out Cross-Check warning(s) are grouped in "
                    "the dedicated section below."
                )
            st.dataframe(
                build_preview_issues_df(display.generic_yellow_issues),
                width="stretch",
                hide_index=True,
            )
        elif display.has_cross_check_issues:
            st.caption(
                f"All {display.cross_check_count} Yellow warning(s) are "
                "Schedule & Call-Out Cross-Check items grouped below."
            )

    if display.has_cross_check_issues:
        _render_schedule_cross_check_section(
            display,
            auth_context=auth_context,
            session_map=session_map,
            db_degraded=db_degraded,
        )

    if display.shift_before_after_rows:
        st.markdown(
            f"#### Historical Shift Modifications (Before -> After) "
            f"({len(display.shift_before_after_rows)} field change(s))"
        )
        st.dataframe(
            build_shift_before_after_df(display.shift_before_after_rows),
            width="stretch",
            hide_index=True,
        )

    if display.green_blue_issues:
        with st.expander(
            f"{PREVIEW_SEVERITY_LABELS[PreviewSeverity.GREEN_BLUE]} "
            f"({display.green_blue_count} automatic item(s))",
            expanded=display.highest_severity is PreviewSeverity.GREEN_BLUE,
        ):
            if display.incomplete_duty_count > 0:
                st.caption(
                    f"Duty log incomplete on {display.incomplete_duty_count} shift(s): "
                    "excluded from duty averages only; driving and break observations remain intact."
                )
            st.dataframe(
                build_preview_issues_df(display.green_blue_issues),
                width="stretch",
                hide_index=True,
            )

    # 3. Driver validation & speed coverage summary + Hub reconciliation
    if display.driver_validation_rows:
        st.markdown("### ✅ Driver Validation & Speed Coverage Summary")
        st.dataframe(
            build_driver_validation_df(display.driver_validation_rows),
            width="stretch",
            hide_index=True,
        )

    if display.hub_summary_rows:
        st.markdown("### 🏢 Hub Reconciliation Summary (CSV 3)")
        st.dataframe(
            build_hub_reconciliation_df(display.hub_summary_rows),
            width="stretch",
            hide_index=True,
        )

    # 4. Before / After ranking impact (`legacy` vs `scorecard`)
    if display.ranking_impact_rows:
        st.markdown("### 📊 Predicted Before -> After Ranking Impact")
        legacy_moved = sum(
            1 for r in display.ranking_impact_rows if r.mode == "legacy" and r.changed
        )
        scorecard_moved = sum(
            1
            for r in display.ranking_impact_rows
            if r.mode == "scorecard" and r.changed
        )
        st.caption(
            f"Ranking window: {display.ranking_window.start_date.isoformat()} to "
            f"{display.ranking_window.end_date.isoformat()} · "
            f"Legacy mode changes: {legacy_moved} · "
            f"Scorecard mode changes: {scorecard_moved}"
        )
        st.dataframe(
            build_ranking_impact_df(display.ranking_impact_rows),
            width="stretch",
            hide_index=True,
        )


def _build_sanitized_commit_summary(
    result: SamsaraImportCommitResult,
) -> dict[str, Any]:
    """Builds a sanitized, JSON-safe commit receipt (zero raw CSV bytes or addresses)."""
    return {
        "committed": result.committed,
        "is_noop_duplicate": result.is_noop_duplicate,
        "batch_id": result.batch_id,
        "existing_committed_batch_id": result.existing_committed_batch_id,
        "batch_status": result.batch_status,
        "actor": result.actor,
        "source_digest": result.source_digest,
        "preview_fingerprint": result.preview_fingerprint,
        "window_start": result.effective_window.start_date.isoformat(),
        "window_end": result.effective_window.end_date.isoformat(),
        "inserted_shift_count": result.inserted_shift_count,
        "updated_shift_count": result.updated_shift_count,
        "unchanged_shift_count": result.unchanged_shift_count,
        "skipped_shift_count": result.skipped_shift_count,
        "ranking_snapshot_id": (
            result.ranking_snapshot.snapshot_id
            if result.ranking_snapshot is not None
            else None
        ),
        "cache_epoch": result.cache_epoch,
    }


def _render_consent_and_commit_section(
    display: SamsaraPreviewDisplayModel,
    *,
    session_map: MutableMapping[str, Any],
    db_degraded: bool,
    consent_reset_this_run: bool,
    preview_changed_oob: bool,
) -> tuple[bool, bool, bool, bool]:
    """Renders explicit consent checkbox (Yellow only) and deliberate Commit button (Row 33b).

    Returns `(yellow_acknowledged, commit_enabled, commit_clicked, stale_from_widget)`.
    """
    st.divider()
    st.subheader("🚀 Confirm & Commit Import")

    stale_from_widget = False
    yellow_ack = False
    pending_ack_reset = bool(session_map.pop(SAMSARA_PENDING_ACK_RESET_KEY, False))

    if display.requires_yellow_ack and not display.is_noop:
        # Reset strictly BEFORE instantiating the widget key (legal in real Streamlit).
        if consent_reset_this_run or pending_ack_reset:
            session_map[SAMSARA_YELLOW_ACK_KEY] = False
        raw_ack = bool(
            st.checkbox(
                f"I have reviewed all {display.yellow_count} Yellow warning(s) above "
                "and explicitly acknowledge committing this import (CSV 2 takes precedence).",
                value=False,
                key=SAMSARA_YELLOW_ACK_KEY,
                disabled=db_degraded,
            )
        )
        # NEVER mutate or delete `session_map[SAMSARA_YELLOW_ACK_KEY]` after instantiation!
        if consent_reset_this_run:
            if preview_changed_oob and raw_ack:
                stale_from_widget = True
            yellow_ack = False
            if raw_ack:
                session_map[SAMSARA_PENDING_ACK_RESET_KEY] = True
        else:
            yellow_ack = raw_ack

    already_committed = (
        session_map.get(SAMSARA_COMMITTED_FINGERPRINT_KEY)
        == display.preview_fingerprint
    )
    commit_enabled = (
        not db_degraded
        and not display.is_blocked
        and not display.is_noop
        and not already_committed
        and not preview_changed_oob
        and (not display.requires_yellow_ack or yellow_ack)
    )

    if db_degraded:
        st.caption("Commit is disabled while the database connection is degraded.")
    elif display.is_blocked:
        st.caption("Commit is disabled until all Red issues above are resolved.")
    elif display.is_noop or already_committed:
        st.caption(
            "No new or modified shifts to commit (already imported or unchanged)."
        )
    elif preview_changed_oob:
        st.caption(
            "Preview changed due to updated database state. Review the refreshed "
            "preview above before committing."
        )
    elif display.requires_yellow_ack and not yellow_ack:
        st.caption(
            "Check the explicit acknowledgement box above to enable Commit Import."
        )
    else:
        st.caption(
            "No automatic submit occurs — click Commit Import when ready to save "
            "this batch atomically."
        )

    commit_clicked = bool(
        st.button(
            "✅ Commit Import",
            key=SAMSARA_COMMIT_BUTTON_KEY,
            disabled=not commit_enabled,
            type="primary",
        )
    )
    return yellow_ack, commit_enabled, commit_clicked, stale_from_widget


def _store_sanitized_preview_metadata(
    session_map: MutableMapping[str, Any],
    preview: ImportPreviewResult,
    *,
    include_widget_key: bool = True,
) -> bool:
    """Stores sanitized preview metadata under `samsara_*` keys; clears consent if changed."""
    prev_fp = session_map.get(SAMSARA_LAST_PREVIEW_FINGERPRINT_KEY)
    consent_cleared = False
    if prev_fp is not None and prev_fp != preview.preview_fingerprint:
        consent_cleared = clear_stale_samsara_consent_state(
            session_map, include_widget_key=include_widget_key
        )

    session_map[SAMSARA_LAST_PREVIEW_FINGERPRINT_KEY] = preview.preview_fingerprint
    session_map[SAMSARA_LAST_PREVIEW_META_KEY] = {
        "preview_fingerprint": preview.preview_fingerprint,
        "source_digest": preview.source_digest,
        "actor": preview.actor,
        "rule_version": preview.rule_version,
        "highest_severity": (
            preview.highest_severity.value
            if preview.highest_severity is not None
            else None
        ),
        "red_count": preview.red_count,
        "yellow_count": preview.yellow_count,
        "green_blue_count": preview.green_blue_count,
        "yellow_issue_ids": list(preview.yellow_issue_ids),
        "covered_window_start": (
            preview.covered_window.start_date.isoformat()
            if preview.covered_window is not None
            else None
        ),
        "covered_window_end": (
            preview.covered_window.end_date.isoformat()
            if preview.covered_window is not None
            else None
        ),
    }
    return consent_cleared


def render_samsara_import_view(
    *,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    as_of_date: date | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> SamsaraUploadViewResult | None:
    """Renders the Manager-only Samsara CSV upload, identity & preview view (Rows 32a–33a)."""
    try:
        ctx = require_explicit_manager(auth_context)
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to access Samsara CSV Imports."
        )
        return None

    if bool(st.session_state.get("db_read_error", False)):
        st.warning(
            "Database connection is currently degraded. Samsara CSV Imports are "
            "temporarily unavailable until connectivity is restored."
        )
        return None

    st.subheader("📥 Samsara CSV Import")
    st.caption(
        "Upload 1 to N Samsara CSV files (Driver Summary, Shift Detail, and/or Hub "
        "Summary) in any order or filename. Files are detected strictly by headers "
        "and analyzed read-only without saving raw uploads."
    )

    with st.expander("📋 Samsara AI Export Prompt (Copy & Run)", expanded=False):
        try:
            prompt_text = load_samsara_export_prompt_text()
        except OSError:
            logger.exception("Failed to read canonical Samsara export prompt file.")
            st.warning("Unable to load the Samsara AI export prompt file right now.")
        else:
            st.code(prompt_text, language="text")

    ref_today = as_of_date if as_of_date is not None else get_hub_today()
    use_explicit_window = bool(
        st.checkbox(
            "Specify explicit PT reporting window (optional)",
            value=False,
            key="samsara_use_explicit_window",
        )
    )

    selected_window: DateWindow | None = None
    if use_explicit_window:
        w_col1, w_col2 = st.columns(2)
        with w_col1:
            start_date = st.date_input(
                "Reporting Window Start (PT)",
                value=ref_today - timedelta(days=13),
                key="samsara_window_start",
            )
        with w_col2:
            end_date = st.date_input(
                "Reporting Window End (PT)",
                value=ref_today,
                key="samsara_window_end",
            )
        if start_date > end_date:
            clear_stale_samsara_derived_state(
                cast(MutableMapping[str, Any], st.session_state)
            )
            st.session_state.pop(SAMSARA_UPLOAD_SIGNATURE_KEY, None)
            st.error("Reporting window start date must be on or before end date.")
            return None
        selected_window = DateWindow(start_date=start_date, end_date=end_date)

    uploaded_files = st.file_uploader(
        "Upload Samsara CSV files (1..N files, any order or filename)",
        type=["csv"],
        accept_multiple_files=True,
        key="samsara_uploader",
    )
    uploads = extract_raw_csv_uploads(uploaded_files)
    signature = compute_upload_input_signature(uploads, selected_window)
    stale_cleared = sync_upload_signature_and_clear_stale_state(
        cast(MutableMapping[str, Any], st.session_state), signature
    )

    if not uploads:
        st.info(
            "Drop 1 to N Samsara CSV files above to detect file types and begin "
            "read-only validation."
        )
        effective_runner = async_runner if async_runner is not None else run_async
        history_res = render_samsara_import_history(
            auth_context=ctx,
            session_factory=session_factory,
            as_of_date=ref_today,
            async_runner=effective_runner,
        )
        return SamsaraUploadViewResult(
            upload_signature=signature,
            stale_state_cleared=stale_cleared,
            selected_window=selected_window,
            covered_window=None,
            source_digest="",
            detected_files=(),
            file_kinds_present=(),
            proposal=None,
            history_result=history_res,
        )

    session_map = cast(MutableMapping[str, Any], st.session_state)
    existing_decisions = get_stored_identity_decisions(session_map)
    existing_shift_decisions = get_stored_shift_match_decisions(session_map)

    try:
        preview_bundle = load_samsara_import_preview(
            uploads,
            auth_context=ctx,
            selected_window=selected_window,
            identity_decisions=tuple(existing_decisions.values()),
            shift_match_decisions=tuple(existing_shift_decisions.values()),
            as_of_date=ref_today,
            session_factory=session_factory,
            async_runner=async_runner,
        )
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to analyze Samsara CSV uploads."
        )
        return None
    except Exception:
        logger.exception("Failed to build read-only Samsara CSV import preview.")
        st.warning(
            "Unable to analyze uploaded Samsara CSV files right now. "
            "Please try again shortly."
        )
        return None

    proposal = preview_bundle.reconciled.proposal
    detected_files = build_detected_upload_summaries(proposal)
    source_digest = proposal.source_digest or compute_batch_source_digest(
        [f.sha256 for f in detected_files]
    )

    st.dataframe(
        build_uploaded_files_summary_df(detected_files),
        width="stretch",
        hide_index=True,
    )

    window_caption = (
        f" · Covered PT window: {proposal.covered_window.start_date.isoformat()} "
        f"to {proposal.covered_window.end_date.isoformat()}"
        if proposal.covered_window is not None
        else ""
    )
    st.caption(
        f"Batch content digest: `{source_digest[:16]}…` ({len(detected_files)} file(s))"
        f"{window_caption}"
    )

    if proposal.is_summary_only:
        st.warning(
            "CSV 2 · Shift Detail is required to import shift activity. "
            "Summary files alone cannot fabricate individual shift records."
        )
    elif any(f.file_kind is None for f in detected_files):
        st.warning(
            "One or more uploaded files could not be matched to a recognized "
            "Samsara CSV header signature."
        )

    db_degraded = bool(st.session_state.get("db_read_error", False))
    (
        new_decisions,
        auto_resolved_count,
        auto_skipped_count,
        incomplete_duty_count,
    ) = _render_identity_resolution_section(
        proposal,
        existing_decisions=existing_decisions,
        db_degraded=db_degraded,
    )

    new_shift_decisions = _render_shift_match_resolution_section(
        proposal,
        existing_decisions=existing_shift_decisions,
        db_degraded=db_degraded,
    )

    consent_state_cleared = False
    new_decisions_digest = compute_identity_decisions_digest(new_decisions)
    prev_decisions_digest = session_map.get(SAMSARA_IDENTITY_DECISIONS_DIGEST_KEY)
    if new_decisions:
        session_map[SAMSARA_IDENTITY_DECISIONS_KEY] = dict(new_decisions)
        session_map[SAMSARA_IDENTITY_DECISIONS_DIGEST_KEY] = new_decisions_digest
    else:
        session_map.pop(SAMSARA_IDENTITY_DECISIONS_KEY, None)
        session_map.pop(SAMSARA_IDENTITY_DECISIONS_DIGEST_KEY, None)

    new_shift_digest = compute_shift_match_decisions_digest(new_shift_decisions)
    prev_shift_digest = session_map.get(SAMSARA_SHIFT_DECISIONS_DIGEST_KEY)
    if new_shift_decisions:
        session_map[SAMSARA_SHIFT_DECISIONS_KEY] = dict(new_shift_decisions)
        session_map[SAMSARA_SHIFT_DECISIONS_DIGEST_KEY] = new_shift_digest
    else:
        session_map.pop(SAMSARA_SHIFT_DECISIONS_KEY, None)
        session_map.pop(SAMSARA_SHIFT_DECISIONS_DIGEST_KEY, None)

    decisions_changed = (
        new_decisions != existing_decisions
        or new_shift_decisions != existing_shift_decisions
    )
    if decisions_changed:
        clear_stale_samsara_consent_state(session_map)
        consent_state_cleared = True
        try:
            preview_bundle = load_samsara_import_preview(
                uploads,
                auth_context=ctx,
                selected_window=selected_window,
                identity_decisions=tuple(new_decisions.values()),
                shift_match_decisions=tuple(new_shift_decisions.values()),
                as_of_date=ref_today,
                session_factory=session_factory,
                async_runner=async_runner,
            )
            proposal = preview_bundle.reconciled.proposal
        except AuthorizationError:
            st.error(
                "Dispatch Manager authorization is required to re-evaluate import preview."
            )
            return None
        except Exception:
            logger.exception(
                "Failed to rebuild Samsara import preview with updated decisions."
            )
            st.warning(
                "Unable to re-evaluate import preview selections right now. "
                "Please try again shortly."
            )
            return None
    elif (
        prev_decisions_digest is not None
        and prev_decisions_digest != new_decisions_digest
    ) or (prev_shift_digest is not None and prev_shift_digest != new_shift_digest):
        clear_stale_samsara_consent_state(session_map)
        consent_state_cleared = True

    prev_last_fp = session_map.get(SAMSARA_LAST_PREVIEW_FINGERPRINT_KEY)
    prev_ack_fp = session_map.get(SAMSARA_ACK_FINGERPRINT_KEY)
    had_prior_ack = bool(session_map.get(SAMSARA_YELLOW_ACK_KEY, False))

    if _store_sanitized_preview_metadata(session_map, preview_bundle.preview):
        consent_state_cleared = True

    current_fp = preview_bundle.preview.preview_fingerprint
    fp_changed_from_prior = prev_last_fp is not None and prev_last_fp != current_fp
    ack_fp_mismatched = prev_ack_fp is not None and prev_ack_fp != current_fp
    preview_changed_oob = (
        fp_changed_from_prior and not decisions_changed and not stale_cleared
    )
    consent_reset_this_run = (
        decisions_changed or fp_changed_from_prior or ack_fp_mismatched or stale_cleared
    )
    session_map[SAMSARA_ACK_FINGERPRINT_KEY] = current_fp

    stale_preview_detected = False
    if preview_changed_oob and (had_prior_ack or ack_fp_mismatched):
        stale_preview_detected = True
        st.warning(
            "Preview changed since your last review because database state was "
            "updated. Prior acknowledgement was cleared — review the refreshed "
            "preview before committing."
        )

    preview_display = build_samsara_preview_display_model(preview_bundle)
    _render_three_tier_preview_section(
        preview_display,
        auth_context=ctx,
        session_map=session_map,
        db_degraded=db_degraded,
    )

    (
        yellow_acknowledged,
        commit_enabled,
        commit_clicked,
        stale_from_widget,
    ) = _render_consent_and_commit_section(
        preview_display,
        session_map=session_map,
        db_degraded=db_degraded,
        consent_reset_this_run=consent_reset_this_run,
        preview_changed_oob=preview_changed_oob,
    )
    if stale_from_widget and not stale_preview_detected:
        stale_preview_detected = True
        st.warning(
            "Preview changed since your last review. Prior acknowledgement was "
            "cleared — review the refreshed preview and re-confirm before committing."
        )

    commit_result: SamsaraImportCommitResult | None = None
    commit_error: str | None = None
    fresh_preview_after_stale: ImportPreviewResult | None = None
    effective_preview_result: ImportPreviewResult = preview_bundle.preview

    if commit_clicked and commit_enabled:
        try:
            commit_result = submit_samsara_import(
                uploads,
                preview_result=preview_bundle.preview,
                explicitly_acknowledged=(
                    yellow_acknowledged
                    if preview_display.requires_yellow_ack
                    else False
                ),
                acknowledged_yellow_issue_ids=(
                    preview_bundle.preview.yellow_issue_ids
                    if preview_display.requires_yellow_ack
                    else ()
                ),
                auth_context=ctx,
                selected_window=selected_window,
                identity_decisions=tuple(new_decisions.values()),
                shift_match_decisions=tuple(new_shift_decisions.values()),
                as_of_date=ref_today,
                session_factory=session_factory,
                async_runner=async_runner,
                db_degraded=db_degraded,
            )
        except AuthorizationError:
            clear_stale_samsara_consent_state(session_map, include_widget_key=False)
            st.error(
                "Dispatch Manager authorization is required to commit Samsara CSV imports."
            )
            return None
        except SamsaraImportStalePreviewError as stale_err:
            _store_sanitized_preview_metadata(
                session_map, stale_err.fresh_preview, include_widget_key=False
            )
            clear_stale_samsara_consent_state(session_map, include_widget_key=False)
            session_map[SAMSARA_ACK_FINGERPRINT_KEY] = (
                stale_err.fresh_preview.preview_fingerprint
            )
            stale_preview_detected = True
            fresh_preview_after_stale = stale_err.fresh_preview
            effective_preview_result = stale_err.fresh_preview
            yellow_acknowledged = False
            consent_state_cleared = True
            st.warning(
                "Import preview became stale due to a concurrent update. Prior "
                "acknowledgement was cleared — review the refreshed preview "
                f"({format_preview_severity(stale_err.fresh_preview.highest_severity)}, "
                f"fingerprint `{stale_err.fresh_preview.preview_fingerprint[:16]}…`) "
                "before committing."
            )
        except SamsaraImportBlockedError:
            clear_stale_samsara_consent_state(session_map, include_widget_key=False)
            yellow_acknowledged = False
            commit_error = "Import is blocked by Red issues. Resolve all Red errors before committing."
            session_map["samsara_commit_error"] = commit_error
            st.error(commit_error)
        except SamsaraImportAcknowledgementRequiredError:
            clear_stale_samsara_consent_state(session_map, include_widget_key=False)
            yellow_acknowledged = False
            commit_error = (
                "Explicit acknowledgement of every current Yellow warning is required "
                "before committing."
            )
            session_map["samsara_commit_error"] = commit_error
            st.warning(commit_error)
        except Exception:
            logger.exception("Failed to commit Samsara CSV import.")
            clear_stale_samsara_consent_state(session_map, include_widget_key=False)
            yellow_acknowledged = False
            commit_error = (
                "Unable to commit Samsara CSV import right now. No changes were "
                "saved; please review and retry once connectivity is healthy."
            )
            session_map["samsara_commit_error"] = commit_error
            st.error(commit_error)
        else:
            if commit_result.committed:
                session_map[SAMSARA_COMMITTED_FINGERPRINT_KEY] = current_fp
                session_map[SAMSARA_LAST_COMMIT_SUMMARY_KEY] = (
                    _build_sanitized_commit_summary(commit_result)
                )
                session_map.pop("samsara_commit_error", None)
                clear_stale_samsara_consent_state(session_map, include_widget_key=False)
                yellow_acknowledged = False
                snap_text = (
                    f" · Ranking Snapshot #{commit_result.ranking_snapshot.snapshot_id}"
                    if commit_result.ranking_snapshot is not None
                    and commit_result.ranking_snapshot.snapshot_id is not None
                    else ""
                )
                st.success(
                    f"Committed Samsara Import Batch #{commit_result.batch_id} "
                    f"({commit_result.inserted_shift_count} inserted, "
                    f"{commit_result.updated_shift_count} updated, "
                    f"{commit_result.unchanged_shift_count} unchanged, "
                    f"{commit_result.skipped_shift_count} skipped{snap_text})."
                )
            elif commit_result.is_noop_duplicate:
                session_map[SAMSARA_COMMITTED_FINGERPRINT_KEY] = current_fp
                clear_stale_samsara_consent_state(session_map, include_widget_key=False)
                yellow_acknowledged = False
                existing_txt = (
                    f" (already committed as Batch #{commit_result.existing_committed_batch_id})"
                    if commit_result.existing_committed_batch_id is not None
                    else ""
                )
                st.info(
                    f"No new shifts to import{existing_txt}; no new batch or ranking "
                    "snapshot was written."
                )
    else:
        prior_receipt = session_map.get(SAMSARA_LAST_COMMIT_SUMMARY_KEY)
        if (
            isinstance(prior_receipt, Mapping)
            and prior_receipt.get("committed") is True
            and prior_receipt.get("batch_id") is not None
        ):
            st.info(
                f"Last committed batch for this upload: Batch #{prior_receipt['batch_id']} "
                f"({prior_receipt.get('inserted_shift_count', 0)} inserted, "
                f"{prior_receipt.get('updated_shift_count', 0)} updated)."
            )

    effective_runner = async_runner if async_runner is not None else run_async
    history_res = render_samsara_import_history(
        auth_context=ctx,
        session_factory=session_factory,
        as_of_date=ref_today,
        async_runner=effective_runner,
    )

    unresolved_identity_count = sum(
        1
        for cand in proposal.identity_classification.candidates
        if cand.source_identity_key not in proposal.resolved_identities_by_source_key
        and cand.source_identity_key
        not in proposal.identity_classification.skipped_source_keys
    )

    return SamsaraUploadViewResult(
        upload_signature=signature,
        stale_state_cleared=stale_cleared,
        selected_window=selected_window,
        covered_window=proposal.covered_window,
        source_digest=source_digest,
        detected_files=detected_files,
        file_kinds_present=proposal.file_kinds_present,
        proposal=proposal,
        identity_decisions=MappingProxyType(dict(new_decisions)),
        auto_resolved_identity_count=auto_resolved_count,
        auto_skipped_identity_count=auto_skipped_count,
        unresolved_identity_count=unresolved_identity_count,
        incomplete_duty_shift_count=incomplete_duty_count,
        consent_state_cleared=consent_state_cleared,
        shift_match_decisions=MappingProxyType(dict(new_shift_decisions)),
        preview_bundle=preview_bundle,
        preview_result=effective_preview_result,
        preview_display=preview_display,
        yellow_acknowledged=yellow_acknowledged,
        commit_enabled=commit_enabled,
        commit_result=commit_result,
        commit_error=commit_error,
        stale_preview_detected=stale_preview_detected,
        fresh_preview_after_stale=fresh_preview_after_stale,
        history_result=history_res,
    )


__all__ = [
    "CSV_FILE_KIND_LABELS",
    "IDENTITY_ACTION_LABELS",
    "IDENTITY_ACTION_OPTIONS",
    "PREVIEW_SEVERITY_LABELS",
    "SAMSARA_ACK_FINGERPRINT_KEY",
    "SAMSARA_COMMITTED_FINGERPRINT_KEY",
    "SAMSARA_COMMIT_BUTTON_KEY",
    "SAMSARA_CONSENT_STATE_KEYS",
    "SAMSARA_CROSSCHECK_DRIVER_SELECT_KEY",
    "SAMSARA_CROSSCHECK_EXCEPTIONS_BTN_KEY",
    "SAMSARA_CROSSCHECK_PER_DRIVER_TOGGLE_KEY",
    "SAMSARA_CROSSCHECK_SCORECARD_BTN_KEY",
    "SAMSARA_DERIVED_STATE_KEYS",
    "SAMSARA_DERIVED_STATE_PREFIXES",
    "SAMSARA_EXPORT_PROMPT_PATH",
    "SAMSARA_IDENTITY_DECISIONS_DIGEST_KEY",
    "SAMSARA_IDENTITY_DECISIONS_KEY",
    "SAMSARA_LAST_COMMIT_SUMMARY_KEY",
    "SAMSARA_LAST_PREVIEW_FINGERPRINT_KEY",
    "SAMSARA_LAST_PREVIEW_META_KEY",
    "SAMSARA_PENDING_ACK_RESET_KEY",
    "SAMSARA_SHIFT_DECISIONS_DIGEST_KEY",
    "SAMSARA_SHIFT_DECISIONS_KEY",
    "SAMSARA_UPLOAD_SIGNATURE_KEY",
    "SAMSARA_YELLOW_ACK_KEY",
    "SHIFT_MATCH_ACTION_LABELS",
    "SHIFT_MATCH_ACTION_OPTIONS",
    "SHIFT_MATCH_ISSUE_CODES",
    "VALIDATION_STATUS_LABELS",
    "DetectedUploadFileSummary",
    "DriverValidationDisplayRow",
    "HubSummaryDisplayRow",
    "PreviewIssueDisplayRow",
    "RankingImpactDisplayRow",
    "SamsaraPreviewDisplayModel",
    "SamsaraUploadViewResult",
    "ShiftBeforeAfterDisplayRow",
    "build_cross_check_issues_df",
    "build_detected_upload_summaries",
    "build_driver_validation_df",
    "build_hub_reconciliation_df",
    "build_preview_issues_df",
    "build_ranking_impact_df",
    "build_samsara_preview_display_model",
    "build_shift_before_after_df",
    "build_uploaded_files_summary_df",
    "clear_stale_samsara_consent_state",
    "clear_stale_samsara_derived_state",
    "compute_identity_decisions_digest",
    "compute_shift_match_decisions_digest",
    "compute_upload_input_signature",
    "extract_raw_csv_uploads",
    "format_csv_file_kind",
    "format_preview_severity",
    "format_validation_status",
    "get_stored_identity_decisions",
    "get_stored_shift_match_decisions",
    "identity_widget_key_token",
    "load_samsara_export_prompt_text",
    "load_samsara_import_preview",
    "load_samsara_import_proposal",
    "render_samsara_import_view",
    "run_async",
    "shift_match_widget_key_token",
    "submit_samsara_import",
    "sync_upload_signature_and_clear_stale_state",
]
