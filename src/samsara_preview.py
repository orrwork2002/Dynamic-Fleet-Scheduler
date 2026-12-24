"""Read-only Samsara import proposal resolution and reconciliation (`D-014h`, Rows 25a/25b).

Combines the pure CSV parser/matcher (`src/samsara_csv.py`), pure performance
calculation engine (`src/performance_engine.py`), and read-only reference loader
(`src/samsara_import_store.py`) to resolve and reconcile an uploaded batch of 1..N
Samsara CSV files:
- Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
- Performs ZERO database writes (no roster, mapping, archived driver, shift, batch,
  ranking snapshot, or default-seed mutations).
- Reuses `parse_samsara_uploads`, `filter_shifts_by_window`, `classify_driver_identities`,
  `match_and_diff_shifts`, `compute_batch_source_digest`, `reduce_productivity`,
  `resolve_driver_speeding`, `resolve_hub_speeding`, `compare_driver_summary`, and
  `compare_hub_summaries` directly with zero duplicated arithmetic or matching logic.
- Overlays accepted inserts/updates in memory under CSV 2 precedence, classifies all
  three severity tiers (`RED`, `YELLOW`, `GREEN_BLUE`), enriches historical edits with
  Before -> After deltas, and validates/invalidates CSV 1 speed bridges cleanly.

Zero `streamlit` imports. Ranking impact calculation and full D-014h preview binding
belong to Row 25c.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType

from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import AuthContext, format_manager_actor, require_explicit_manager
from src.performance_engine import (
    SPEEDING_UNAVAILABLE_LABEL,
    compare_driver_summary,
    compare_hub_summaries,
    filter_shifts_in_window,
    format_seconds_hm,
    reduce_productivity,
    resolve_driver_speeding,
    resolve_hub_speeding,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    CsvFileKind,
    DateWindow,
    DriverIdentityKind,
    DriverProductivitySummaryDTO,
    DriverSafetySummaryDTO,
    DriverValidationStatus,
    IdentityDecision,
    IdentityResolutionAction,
    PerformancePolicyConfig,
    PreviewIssue,
    PreviewSeverity,
    SamsaraDriverSummaryDTO,
    SamsaraHubSummaryDTO,
    SamsaraShiftRecordDTO,
    ShiftDiffOperation,
    ShiftDiffRecord,
    SpeedingProvenance,
    SummaryValidationResult,
)
from src.performance_store import get_performance_policy_in_session
from src.samsara_csv import (
    CsvImportLimits,
    IdentityClassificationResult,
    ParsedShiftRow,
    ParsedUploadBundle,
    RawCsvUpload,
    ShiftMatchDecision,
    ShiftMatchResult,
    classify_driver_identities,
    compute_batch_source_digest,
    filter_shifts_by_window,
    match_and_diff_shifts,
    parse_samsara_uploads,
)
from src.samsara_import_store import (
    ImportReferenceState,
    SessionFactory,
    load_import_reference_state_in_session,
    run_import_read_session,
)

__all__ = [
    "ImportProposal",
    "ReconciledImportProposal",
    "reconcile_import_proposal",
    "resolve_and_reconcile_import_proposal",
    "resolve_and_reconcile_import_proposal_in_session",
    "resolve_import_proposal",
    "resolve_import_proposal_in_session",
]


def _make_proposal_issue_id(
    severity: PreviewSeverity,
    code: str,
    filename: str,
    physical_row: int | None = None,
    extra: str = "",
) -> str:
    raw = f"proposal:{severity.value}:{code}:{filename}:{physical_row or 0}:{extra}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"{code.lower()}_{digest}"


@dataclass(frozen=True)
class ImportProposal:
    """Read-only resolved Samsara import proposal (prior to reconciliation & binding)."""

    actor: str
    source_digest: str
    file_kinds_present: tuple[CsvFileKind, ...]
    parsed_bundle: ParsedUploadBundle
    reference_state: ImportReferenceState
    selected_window: DateWindow | None
    covered_window: DateWindow | None
    has_explicit_reporting_window: bool
    is_summary_only: bool
    in_window_shift_rows: tuple[ParsedShiftRow, ...]
    excluded_shift_rows: tuple[ParsedShiftRow, ...]
    identity_classification: IdentityClassificationResult
    resolved_identities_by_source_key: Mapping[str, CanonicalDriverIdentity]
    provisional_archived_identities_by_source_key: Mapping[str, CanonicalDriverIdentity]
    driver_summaries: tuple[SamsaraDriverSummaryDTO, ...]
    hub_summaries: tuple[SamsaraHubSummaryDTO, ...]
    shift_match: ShiftMatchResult
    matching_committed_batch_ids: tuple[int, ...]
    matching_committed_file_batches: Mapping[str, tuple[int, ...]]
    issues: tuple[PreviewIssue, ...]
    identity_decisions: tuple[IdentityDecision, ...] = ()
    shift_match_decisions: tuple[ShiftMatchDecision, ...] = ()

    @property
    def red_issues(self) -> tuple[PreviewIssue, ...]:
        return tuple(i for i in self.issues if i.severity is PreviewSeverity.RED)

    @property
    def yellow_issues(self) -> tuple[PreviewIssue, ...]:
        return tuple(i for i in self.issues if i.severity is PreviewSeverity.YELLOW)

    @property
    def green_blue_issues(self) -> tuple[PreviewIssue, ...]:
        return tuple(i for i in self.issues if i.severity is PreviewSeverity.GREEN_BLUE)

    @property
    def red_count(self) -> int:
        return len(self.red_issues)

    @property
    def yellow_count(self) -> int:
        return len(self.yellow_issues)

    @property
    def green_blue_count(self) -> int:
        return len(self.green_blue_issues)

    @property
    def highest_severity(self) -> PreviewSeverity | None:
        if self.red_count > 0:
            return PreviewSeverity.RED
        if self.yellow_count > 0:
            return PreviewSeverity.YELLOW
        if self.green_blue_count > 0:
            return PreviewSeverity.GREEN_BLUE
        return None

    @property
    def has_red_issues(self) -> bool:
        return self.red_count > 0

    @property
    def is_exact_committed_duplicate(self) -> bool:
        return bool(self.matching_committed_batch_ids)

    @property
    def is_noop(self) -> bool:
        return (
            not self.has_red_issues
            and self.shift_match.insert_count == 0
            and self.shift_match.update_count == 0
        )


def _max_used_archived_id(
    reference_state: ImportReferenceState,
    resolved: Mapping[str, CanonicalDriverIdentity],
) -> int:
    max_id = 0
    for arch in reference_state.archived_drivers:
        max_id = max(max_id, arch.archived_driver_id)
    for shift in reference_state.existing_shifts:
        if (
            shift.driver_identity.kind is DriverIdentityKind.ARCHIVED
            and shift.driver_identity.archived_driver_id is not None
        ):
            max_id = max(max_id, shift.driver_identity.archived_driver_id)
    for mapping in reference_state.saved_mappings:
        if (
            mapping.target_identity.kind is DriverIdentityKind.ARCHIVED
            and mapping.target_identity.archived_driver_id is not None
        ):
            max_id = max(max_id, mapping.target_identity.archived_driver_id)
    for ident in resolved.values():
        if (
            ident.kind is DriverIdentityKind.ARCHIVED
            and ident.archived_driver_id is not None
        ):
            max_id = max(max_id, ident.archived_driver_id)
    return max_id


def _dedup_issues(issues: Sequence[PreviewIssue]) -> tuple[PreviewIssue, ...]:
    seen: set[str] = set()
    ordered: list[PreviewIssue] = []
    for issue in issues:
        if issue.issue_id not in seen:
            seen.add(issue.issue_id)
            ordered.append(issue)
    return tuple(ordered)


def _resolve_import_proposal_from_reference(
    uploads: Sequence[RawCsvUpload],
    *,
    reference_state: ImportReferenceState,
    actor: str,
    selected_window: DateWindow | None = None,
    identity_decisions: Sequence[IdentityDecision] = (),
    shift_match_decisions: Sequence[ShiftMatchDecision] = (),
    limits: CsvImportLimits | None = None,
    extra_aliases: Mapping[str, str] | None = None,
) -> ImportProposal:
    """Pure proposal resolution over already-loaded read-only `ImportReferenceState`."""
    if selected_window is not None and not isinstance(selected_window, DateWindow):
        raise TypeError(
            f"selected_window must be DateWindow or None, got {type(selected_window).__name__}"
        )

    decision_tuple = tuple(identity_decisions)
    match_decision_tuple = tuple(shift_match_decisions)

    # 1. Bounded header-driven CSV parsing (reuses `parse_samsara_uploads`).
    parsed_bundle = parse_samsara_uploads(
        uploads,
        limits=limits,
        reporting_window=selected_window,
    )
    source_digest = (
        compute_batch_source_digest([f.sha256 for f in parsed_bundle.files])
        if parsed_bundle.files
        else parsed_bundle.source_digest
    )
    file_kinds_present = parsed_bundle.file_kinds_present
    has_shift_file = CsvFileKind.SHIFT_RECORDS in file_kinds_present
    is_summary_only = (not has_shift_file) and (
        CsvFileKind.DRIVER_SUMMARY in file_kinds_present
        or CsvFileKind.HUB_SUMMARY in file_kinds_present
    )

    # 2. Window filtering (never fabricates shifts; never infers summary coverage from rows).
    if selected_window is not None:
        in_window_shift_rows, excluded_shift_rows = filter_shifts_by_window(
            parsed_bundle.shift_rows, selected_window
        )
        covered_window: DateWindow | None = selected_window
    else:
        in_window_shift_rows = parsed_bundle.shift_rows
        excluded_shift_rows = ()
        if in_window_shift_rows:
            min_date = min(sh.shift_date for sh in in_window_shift_rows)
            max_date = max(sh.shift_date for sh in in_window_shift_rows)
            covered_window = DateWindow(start_date=min_date, end_date=max_date)
        else:
            covered_window = None

    excluded_row_coords = {
        (sh.source_filename, sh.physical_row) for sh in excluded_shift_rows
    }
    proposal_issues: list[PreviewIssue] = []
    for issue in parsed_bundle.issues:
        # Preserve ALL RED issues and ALL file-level issues; only suppress non-RED
        # row-level notices for shift rows explicitly excluded by `selected_window`.
        if (
            issue.severity is not PreviewSeverity.RED
            and issue.source is CsvFileKind.SHIFT_RECORDS
            and issue.physical_row is not None
            and (issue.filename, issue.physical_row) in excluded_row_coords
        ):
            continue
        proposal_issues.append(issue)

    if excluded_shift_rows and selected_window is not None:
        proposal_issues.append(
            PreviewIssue(
                issue_id=_make_proposal_issue_id(
                    PreviewSeverity.GREEN_BLUE,
                    "OUT_OF_WINDOW_SHIFTS_EXCLUDED",
                    "(batch)",
                    1,
                    f"{selected_window.start_date.isoformat()}:{selected_window.end_date.isoformat()}:{len(excluded_shift_rows)}",
                ),
                severity=PreviewSeverity.GREEN_BLUE,
                code="OUT_OF_WINDOW_SHIFTS_EXCLUDED",
                filename="(batch)",
                physical_row=1,
                reason=(
                    f"Excluded {len(excluded_shift_rows)} shift row(s) outside selected "
                    f"PT window {selected_window.start_date.isoformat()} to "
                    f"{selected_window.end_date.isoformat()}."
                ),
                source=CsvFileKind.SHIFT_RECORDS,
            )
        )

    if is_summary_only:
        proposal_issues.append(
            PreviewIssue(
                issue_id=_make_proposal_issue_id(
                    PreviewSeverity.RED,
                    "MISSING_SHIFT_RECORDS_CSV",
                    "(batch)",
                    1,
                ),
                severity=PreviewSeverity.RED,
                code="MISSING_SHIFT_RECORDS_CSV",
                filename="(batch)",
                physical_row=1,
                reason=(
                    "Individual Shift Records CSV (CSV 2) is required to import shift "
                    "activity; summary CSVs alone cannot fabricate shift records."
                ),
                remedy="Upload the Individual Shift Records CSV (CSV 2) alongside or instead of summary files.",
                source=CsvFileKind.SHIFT_RECORDS,
            )
        )

    # 3. Content SHA-256 duplicate/renamed re-upload detection (NEVER filename-based).
    # Match active committed batch identity `(content_set_digest, window)` strictly per
    # `uq_samsara_import_batches_active_committed`; when the window differs or is None,
    # fall through to per-file SHA-256 matching (`DUPLICATE_COMMITTED_FILE_DIGEST`).
    matching_batch_refs = (
        reference_state.find_matching_committed_batches(
            content_set_digest=source_digest,
            window=covered_window,
        )
        if parsed_bundle.files and covered_window is not None
        else ()
    )
    matching_committed_batch_ids = tuple(b.batch_id for b in matching_batch_refs)
    matching_file_batches: dict[str, tuple[int, ...]] = {}
    for parsed_file in parsed_bundle.files:
        file_matches = reference_state.find_committed_batches_by_file_sha256(
            parsed_file.sha256
        )
        if file_matches:
            matching_file_batches[parsed_file.sha256] = tuple(
                b.batch_id for b in file_matches
            )

    if matching_committed_batch_ids:
        batch_id_text = ", ".join(f"#{bid}" for bid in matching_committed_batch_ids)
        proposal_issues.append(
            PreviewIssue(
                issue_id=_make_proposal_issue_id(
                    PreviewSeverity.GREEN_BLUE,
                    "DUPLICATE_COMMITTED_BATCH_DIGEST",
                    "(batch)",
                    1,
                    source_digest,
                ),
                severity=PreviewSeverity.GREEN_BLUE,
                code="DUPLICATE_COMMITTED_BATCH_DIGEST",
                filename="(batch)",
                physical_row=1,
                reason=(
                    f"Uploaded file set matches previously committed batch {batch_id_text} "
                    "by content SHA-256; unchanged shifts are handled as no-op."
                ),
            )
        )
    elif matching_file_batches:
        for parsed_file in parsed_bundle.files:
            matched_ids = matching_file_batches.get(parsed_file.sha256)
            if not matched_ids:
                continue
            batch_id_text = ", ".join(f"#{bid}" for bid in matched_ids)
            proposal_issues.append(
                PreviewIssue(
                    issue_id=_make_proposal_issue_id(
                        PreviewSeverity.GREEN_BLUE,
                        "DUPLICATE_COMMITTED_FILE_DIGEST",
                        parsed_file.filename,
                        1,
                        parsed_file.sha256,
                    ),
                    severity=PreviewSeverity.GREEN_BLUE,
                    code="DUPLICATE_COMMITTED_FILE_DIGEST",
                    filename=parsed_file.filename,
                    physical_row=1,
                    reason=(
                        f"File content matches previously committed batch {batch_id_text} "
                        "by SHA-256 regardless of filename; unchanged shifts are skipped."
                    ),
                    source=parsed_file.file_kind,
                )
            )

    # 4. Identity classification (reuses `classify_driver_identities` directly).
    identity_ref = reference_state.to_identity_reference_data(
        extra_aliases=extra_aliases
    )
    identity_classification = classify_driver_identities(
        shift_rows=in_window_shift_rows,
        driver_summaries=parsed_bundle.parsed_driver_summaries,
        reference_data=identity_ref,
        decisions=decision_tuple,
    )
    proposal_issues.extend(identity_classification.issues)

    # Validate explicit archived_driver_id targets against persisted archived drivers,
    # and assign collision-free provisional archived identities for pending new-archive
    # decisions so read-only shift matching & reconciliation include them without DB writes.
    valid_archived_ids = {
        a.archived_driver_id for a in reference_state.archived_drivers
    }
    archived_by_ext_id = {
        a.external_samsara_id.strip(): a
        for a in reference_state.archived_drivers
        if a.external_samsara_id
    }
    effective_resolved: dict[str, CanonicalDriverIdentity] = dict(
        identity_classification.resolved_by_source_key
    )
    provisional_archived: dict[str, CanonicalDriverIdentity] = {}

    for dec in decision_tuple:
        if (
            dec.action is IdentityResolutionAction.ARCHIVE
            and dec.archived_driver_id is not None
            and dec.archived_driver_id not in valid_archived_ids
        ):
            effective_resolved.pop(dec.source_identity_key, None)
            proposal_issues.append(
                PreviewIssue(
                    issue_id=_make_proposal_issue_id(
                        PreviewSeverity.RED,
                        "INVALID_ARCHIVED_DRIVER_TARGET",
                        "(batch)",
                        1,
                        f"{dec.source_identity_key}:{dec.archived_driver_id}",
                    ),
                    severity=PreviewSeverity.RED,
                    code="INVALID_ARCHIVED_DRIVER_TARGET",
                    filename="(batch)",
                    physical_row=1,
                    field_name="Driver name",
                    driver_or_shift_alias=dec.archived_display_label
                    or dec.source_identity_key,
                    reason=(
                        f"Archived driver id={dec.archived_driver_id} does not exist; "
                        "select an existing archived driver or omit archived_driver_id to "
                        "create a new archived driver on commit."
                    ),
                    remedy="Select a valid archived driver or create a new archived performance-only driver.",
                )
            )

    next_provisional_id = _max_used_archived_id(reference_state, effective_resolved) + 1
    for skey in sorted(identity_classification.pending_archive_by_source_key.keys()):
        label, ext_id = identity_classification.pending_archive_by_source_key[skey]
        existing_arch = (
            archived_by_ext_id.get(ext_id.strip())
            if ext_id is not None and ext_id.strip()
            else None
        )
        if existing_arch is not None:
            effective_resolved[skey] = existing_arch.to_identity()
        else:
            prov_ident = CanonicalDriverIdentity.for_archived(
                next_provisional_id,
                label,
                external_samsara_id=ext_id,
            )
            next_provisional_id += 1
            effective_resolved[skey] = prov_ident
            provisional_archived[skey] = prov_ident

    # 5. Shift matching & diffing (reuses `match_and_diff_shifts` directly).
    shift_match = match_and_diff_shifts(
        shift_rows=in_window_shift_rows,
        resolved_identities=effective_resolved,
        skipped_source_keys=identity_classification.skipped_source_keys,
        existing_shifts=reference_state.existing_shifts,
        match_decisions=match_decision_tuple,
    )
    proposal_issues.extend(shift_match.issues)

    # 6. Bind window-scoped CSV 1 summaries to resolved identities / skip state.
    bound_summaries: list[SamsaraDriverSummaryDTO] = []
    if selected_window is not None:
        for summary in parsed_bundle.driver_summaries:
            resolved_ident = effective_resolved.get(summary.source_identity_key)
            val_res = (
                SummaryValidationResult.SKIPPED
                if summary.source_identity_key
                in identity_classification.skipped_source_keys
                else summary.validation_result
            )
            bound_summaries.append(
                replace(
                    summary,
                    resolved_identity=resolved_ident,
                    validation_result=val_res,
                )
            )

    return ImportProposal(
        actor=actor,
        source_digest=source_digest,
        file_kinds_present=file_kinds_present,
        parsed_bundle=parsed_bundle,
        reference_state=reference_state,
        selected_window=selected_window,
        covered_window=covered_window,
        has_explicit_reporting_window=selected_window is not None,
        is_summary_only=is_summary_only,
        in_window_shift_rows=in_window_shift_rows,
        excluded_shift_rows=excluded_shift_rows,
        identity_classification=identity_classification,
        resolved_identities_by_source_key=MappingProxyType(effective_resolved),
        provisional_archived_identities_by_source_key=MappingProxyType(
            provisional_archived
        ),
        driver_summaries=tuple(bound_summaries),
        hub_summaries=parsed_bundle.hub_summaries,
        shift_match=shift_match,
        matching_committed_batch_ids=matching_committed_batch_ids,
        matching_committed_file_batches=MappingProxyType(matching_file_batches),
        issues=_dedup_issues(proposal_issues),
        identity_decisions=decision_tuple,
        shift_match_decisions=match_decision_tuple,
    )


async def resolve_import_proposal_in_session(
    session: AsyncSession,
    uploads: Sequence[RawCsvUpload],
    *,
    auth_context: AuthContext | None,
    selected_window: DateWindow | None = None,
    identity_decisions: Sequence[IdentityDecision] = (),
    shift_match_decisions: Sequence[ShiftMatchDecision] = (),
    limits: CsvImportLimits | None = None,
    extra_aliases: Mapping[str, str] | None = None,
) -> ImportProposal:
    """Resolves 1..N Samsara CSV uploads into a read-only `ImportProposal` inside `session`.

    Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL and performs zero writes.
    """
    ctx = require_explicit_manager(auth_context)
    actor = format_manager_actor(ctx)
    reference_state = await load_import_reference_state_in_session(
        session, auth_context=ctx
    )
    return _resolve_import_proposal_from_reference(
        uploads,
        reference_state=reference_state,
        actor=actor,
        selected_window=selected_window,
        identity_decisions=identity_decisions,
        shift_match_decisions=shift_match_decisions,
        limits=limits,
        extra_aliases=extra_aliases,
    )


async def resolve_import_proposal(
    uploads: Sequence[RawCsvUpload],
    *,
    auth_context: AuthContext | None,
    selected_window: DateWindow | None = None,
    identity_decisions: Sequence[IdentityDecision] = (),
    shift_match_decisions: Sequence[ShiftMatchDecision] = (),
    limits: CsvImportLimits | None = None,
    extra_aliases: Mapping[str, str] | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> ImportProposal:
    """Standalone read-only wrapper around `resolve_import_proposal_in_session`.

    Enforces `require_explicit_manager(auth_context)` BEFORE opening any DB session.
    """
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> ImportProposal:
        return await resolve_import_proposal_in_session(
            db,
            uploads,
            auth_context=ctx,
            selected_window=selected_window,
            identity_decisions=identity_decisions,
            shift_match_decisions=shift_match_decisions,
            limits=limits,
            extra_aliases=extra_aliases,
        )

    return await run_import_read_session(
        _op,
        session=session,
        session_factory=session_factory,
    )


@dataclass(frozen=True)
class ReconciledImportProposal:
    """Read-only reconciled Samsara import proposal with three-tier issue classification (`25b`)."""

    proposal: ImportProposal
    accepted_shifts_all: tuple[SamsaraShiftRecordDTO, ...]
    accepted_shifts_in_window: tuple[SamsaraShiftRecordDTO, ...]
    hub_productivity: DriverProductivitySummaryDTO
    hub_safety: DriverSafetySummaryDTO
    driver_summaries: tuple[SamsaraDriverSummaryDTO, ...]
    driver_validations: tuple[DriverValidationStatus, ...]
    driver_safety_by_key: Mapping[str, DriverSafetySummaryDTO]
    hub_summaries: tuple[SamsaraHubSummaryDTO, ...]
    issues: tuple[PreviewIssue, ...]
    red_count: int
    yellow_count: int
    green_blue_count: int
    highest_severity: PreviewSeverity | None

    def __post_init__(self) -> None:
        actual_red = sum(1 for i in self.issues if i.severity is PreviewSeverity.RED)
        actual_yellow = sum(
            1 for i in self.issues if i.severity is PreviewSeverity.YELLOW
        )
        actual_gb = sum(
            1 for i in self.issues if i.severity is PreviewSeverity.GREEN_BLUE
        )
        if (self.red_count, self.yellow_count, self.green_blue_count) != (
            actual_red,
            actual_yellow,
            actual_gb,
        ):
            raise ValueError(
                "ReconciledImportProposal tier counts must match issues tuple"
            )
        expected_highest: PreviewSeverity | None = None
        if actual_red > 0:
            expected_highest = PreviewSeverity.RED
        elif actual_yellow > 0:
            expected_highest = PreviewSeverity.YELLOW
        elif actual_gb > 0:
            expected_highest = PreviewSeverity.GREEN_BLUE
        if self.highest_severity is not expected_highest:
            raise ValueError(
                f"highest_severity must be {expected_highest!r}, got {self.highest_severity!r}"
            )

    @property
    def red_issues(self) -> tuple[PreviewIssue, ...]:
        return tuple(i for i in self.issues if i.severity is PreviewSeverity.RED)

    @property
    def yellow_issues(self) -> tuple[PreviewIssue, ...]:
        return tuple(i for i in self.issues if i.severity is PreviewSeverity.YELLOW)

    @property
    def green_blue_issues(self) -> tuple[PreviewIssue, ...]:
        return tuple(i for i in self.issues if i.severity is PreviewSeverity.GREEN_BLUE)

    @property
    def is_blocked(self) -> bool:
        return self.red_count > 0

    @property
    def requires_yellow_ack(self) -> bool:
        return self.red_count == 0 and self.yellow_count > 0

    @property
    def yellow_issue_ids(self) -> tuple[str, ...]:
        return tuple(
            i.issue_id for i in self.issues if i.severity is PreviewSeverity.YELLOW
        )

    @property
    def is_noop(self) -> bool:
        return (
            self.red_count == 0
            and self.proposal.shift_match.insert_count == 0
            and self.proposal.shift_match.update_count == 0
        )


_DURATION_DIFF_FIELDS: frozenset[str] = frozenset(
    {
        "driving_seconds",
        "break_seconds",
        "speeding_seconds",
        "on_duty_seconds",
        "speed_tracked_seconds",
    }
)


def _format_exact_hms(seconds: int) -> str:
    hours, rem = divmod(int(seconds), 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _format_diff_field_value(field_name: str, value: object) -> str:
    if value is None:
        return "None"
    if field_name in _DURATION_DIFF_FIELDS and isinstance(value, int):
        return _format_exact_hms(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if field_name == "displayed_speeding_pct":
        return f"{value}%"
    return str(value)


def _enrich_historical_shift_modified_issue(
    issue: PreviewIssue,
    diff: ShiftDiffRecord,
) -> PreviewIssue:
    """Enriches a `HISTORICAL_SHIFT_MODIFIED` Yellow issue with explicit Before -> After deltas."""
    if diff.before is None or diff.after is None or not diff.changed_fields:
        return issue

    before_parts: list[str] = []
    after_parts: list[str] = []
    delta_parts: list[str] = []
    pair_parts: list[str] = []
    all_durations = True

    for field_name in diff.changed_fields:
        before_val = getattr(diff.before, field_name)
        after_val = getattr(diff.after, field_name)
        b_str = _format_diff_field_value(field_name, before_val)
        a_str = _format_diff_field_value(field_name, after_val)
        before_parts.append(f"{field_name}={b_str}")
        after_parts.append(f"{field_name}={a_str}")
        pair_parts.append(f"{field_name}: {b_str} -> {a_str}")

        if field_name in _DURATION_DIFF_FIELDS:
            if isinstance(before_val, int) and isinstance(after_val, int):
                delta_parts.append(f"{field_name}:{after_val - before_val:+d}s")
            else:
                delta_parts.append(f"{field_name}:{b_str}->{a_str}")
        else:
            all_durations = False
            delta_parts.append(f"{field_name}:{b_str}->{a_str}")

    return replace(
        issue,
        reason=(
            f"Historical shift on {diff.shift_date.isoformat()} modified "
            f"(Before -> After: {'; '.join(pair_parts)})."
        ),
        expected_value="; ".join(before_parts),
        computed_value="; ".join(after_parts),
        delta_value="; ".join(delta_parts),
        unit="seconds" if all_durations else "field",
        remedy=issue.remedy
        or "Review Before -> After diff and explicitly acknowledge before commit.",
    )


def _build_accepted_shift_overlay(
    proposal: ImportProposal,
) -> tuple[tuple[SamsaraShiftRecordDTO, ...], tuple[SamsaraShiftRecordDTO, ...]]:
    """Overlays accepted inserts/updates onto existing shifts in memory (zero DB writes)."""
    overlay_by_key: dict[str, SamsaraShiftRecordDTO] = {
        ex.natural_shift_key: ex for ex in proposal.reference_state.existing_shifts
    }

    for diff in proposal.shift_match.diffs:
        if diff.operation is ShiftDiffOperation.INSERT and diff.after is not None:
            s_in = diff.after
            overlay_by_key[diff.logical_shift_key] = SamsaraShiftRecordDTO(
                driver_identity=s_in.driver_identity,
                shift_date=s_in.shift_date,
                driving_seconds=s_in.driving_seconds,
                break_seconds=s_in.break_seconds,
                speeding_seconds=s_in.speeding_seconds,
                natural_shift_key=diff.logical_shift_key,
                on_duty_seconds=s_in.on_duty_seconds,
                speed_tracked_seconds=s_in.speed_tracked_seconds,
                on_duty_start_utc=s_in.on_duty_start_utc,
                first_drive_departure_utc=s_in.first_drive_departure_utc,
                last_drive_return_utc=s_in.last_drive_return_utc,
                off_duty_utc=s_in.off_duty_utc,
                duty_record_incomplete=s_in.duty_record_incomplete,
                quality_codes=s_in.quality_codes,
                samsara_shift_id=s_in.samsara_shift_id,
                shift_record_id=None,
                source_import_batch_id=None,
                last_updated_batch_id=None,
                version=1,
                displayed_speeding_pct=s_in.displayed_speeding_pct,
                data_notes_sanitized=s_in.data_notes_sanitized,
            )
        elif (
            diff.operation is ShiftDiffOperation.UPDATE
            and diff.before is not None
            and diff.after is not None
        ):
            s_in = diff.after
            prior = diff.before
            overlay_by_key[prior.natural_shift_key] = SamsaraShiftRecordDTO(
                driver_identity=s_in.driver_identity,
                shift_date=s_in.shift_date,
                driving_seconds=s_in.driving_seconds,
                break_seconds=s_in.break_seconds,
                speeding_seconds=s_in.speeding_seconds,
                natural_shift_key=prior.natural_shift_key,
                on_duty_seconds=s_in.on_duty_seconds,
                speed_tracked_seconds=s_in.speed_tracked_seconds,
                on_duty_start_utc=s_in.on_duty_start_utc,
                first_drive_departure_utc=s_in.first_drive_departure_utc,
                last_drive_return_utc=s_in.last_drive_return_utc,
                off_duty_utc=s_in.off_duty_utc,
                duty_record_incomplete=s_in.duty_record_incomplete,
                quality_codes=s_in.quality_codes,
                samsara_shift_id=s_in.samsara_shift_id,
                shift_record_id=prior.shift_record_id,
                source_import_batch_id=prior.source_import_batch_id,
                last_updated_batch_id=prior.last_updated_batch_id,
                version=prior.version + 1,
                displayed_speeding_pct=s_in.displayed_speeding_pct,
                data_notes_sanitized=s_in.data_notes_sanitized,
            )

    accepted_all = tuple(
        sorted(
            overlay_by_key.values(),
            key=lambda s: (
                s.shift_date,
                s.driver_identity.canonical_key,
                s.natural_shift_key,
            ),
        )
    )
    accepted_in_window = (
        filter_shifts_in_window(accepted_all, proposal.covered_window)
        if proposal.covered_window is not None
        else accepted_all
    )
    return accepted_all, accepted_in_window


def _extract_csv3_physical_row(issue: PreviewIssue) -> int | None:
    if issue.physical_row is not None:
        return issue.physical_row
    parts = issue.issue_id.split(":")
    if len(parts) >= 2 and parts[0] == "csv3" and parts[1].isdigit():
        return int(parts[1]) + 2
    return None


def reconcile_import_proposal(
    proposal: ImportProposal,
    *,
    policy: PerformancePolicyConfig | None = None,
) -> ReconciledImportProposal:
    """Reconciles an `ImportProposal` in memory against CSV 1 & CSV 3 with three-tier classification.

    - Strictly read-only (zero DB access or mutation).
    - Reuses `src.performance_engine` (`reduce_productivity`, `resolve_driver_speeding`,
      `resolve_hub_speeding`, `compare_driver_summary`, `compare_hub_summaries`).
    - Enforces CSV 2 precedence, exact ±2 min / ±0.02 pp / 0-count / 0-CSV2-edit tolerances,
      validated CSV 1 speed-bridge eligibility & invalidation, and three-tier severity counts.
    """
    eff_policy = policy if policy is not None else PerformancePolicyConfig()
    accepted_all, accepted_in_window = _build_accepted_shift_overlay(proposal)

    hub_productivity = reduce_productivity(
        accepted_in_window,
        policy=eff_policy,
        window=proposal.covered_window,
    )
    hub_safety = resolve_hub_speeding(
        accepted_in_window,
        window=proposal.covered_window,
    )

    skipped_keys = proposal.identity_classification.skipped_source_keys

    # Track drivers touched by the current upload (resolved non-skipped incoming shifts or
    # CSV 1 summary rows) and map parse-level missing/zero tracked-speed row coordinates so:
    # 1. Untouched pre-existing DB drivers never pollute a green-only partial upload.
    # 2. Raw parse-level MISSING_SPEED_TRACKED_DENOMINATOR issues are suppressed ONLY when
    #    skipped or actually replaced by a per-driver bridge-aware Yellow issue.
    touched_driver_keys: set[str] = set()
    skipped_missing_coords: set[tuple[str, int]] = set()
    resolved_missing_coord_to_driver_key: dict[tuple[str, int], str] = {}
    first_untracked_coord_by_driver_key: dict[str, tuple[str, int]] = {}

    for sh in proposal.in_window_shift_rows:
        skey = sh.source_identity_key
        if skey in skipped_keys:
            if sh.speed_tracked_seconds is None:
                skipped_missing_coords.add((sh.source_filename, sh.physical_row))
        elif skey in proposal.resolved_identities_by_source_key:
            d_key = proposal.resolved_identities_by_source_key[skey].canonical_key
            touched_driver_keys.add(d_key)
            if sh.speed_tracked_seconds is None:
                resolved_missing_coord_to_driver_key[
                    (sh.source_filename, sh.physical_row)
                ] = d_key
                first_untracked_coord_by_driver_key.setdefault(
                    d_key, (sh.source_filename, sh.physical_row)
                )
            elif sh.speed_tracked_seconds == 0:
                first_untracked_coord_by_driver_key.setdefault(
                    d_key, (sh.source_filename, sh.physical_row)
                )

    for p_row in proposal.parsed_bundle.parsed_driver_summaries:
        skey = p_row.source_identity_key
        if (
            skey not in skipped_keys
            and skey in proposal.resolved_identities_by_source_key
        ):
            touched_driver_keys.add(
                proposal.resolved_identities_by_source_key[skey].canonical_key
            )

    # Map parsed CSV 1 rows for exact filename / physical_row metadata.
    parsed_c1_by_key = {
        row.source_identity_key: row
        for row in proposal.parsed_bundle.parsed_driver_summaries
    }
    csv1_default_filename = next(
        (
            f.filename
            for f in proposal.parsed_bundle.files
            if f.file_kind is CsvFileKind.DRIVER_SUMMARY
        ),
        "drivers.csv",
    )
    csv3_default_filename = next(
        (
            f.filename
            for f in proposal.parsed_bundle.files
            if f.file_kind is CsvFileKind.HUB_SUMMARY
        ),
        "hub.csv",
    )

    reconciled_driver_summaries: list[SamsaraDriverSummaryDTO] = []
    driver_validations: list[DriverValidationStatus] = []
    reconciled_hub_summaries: list[SamsaraHubSummaryDTO] = list(proposal.hub_summaries)
    reconciliation_issues: list[PreviewIssue] = []

    if proposal.is_summary_only:
        # Summary-only upload is already blocked by RED MISSING_SHIFT_RECORDS_CSV.
        reconciled_driver_summaries = list(proposal.driver_summaries)
        for p_row in proposal.parsed_bundle.parsed_driver_summaries:
            skey = p_row.source_identity_key
            if skey in skipped_keys:
                driver_validations.append(
                    DriverValidationStatus(
                        source_identity_key=skey,
                        driver_label=p_row.source_driver_name,
                        validation_result=SummaryValidationResult.SKIPPED,
                        resolved_identity=None,
                        speed_bridge_eligible=False,
                        reasons=("Skipped row.",),
                    )
                )
            else:
                driver_validations.append(
                    DriverValidationStatus(
                        source_identity_key=skey,
                        driver_label=p_row.source_driver_name,
                        validation_result=SummaryValidationResult.UNVALIDATED,
                        resolved_identity=proposal.resolved_identities_by_source_key.get(
                            skey
                        ),
                        speed_bridge_eligible=False,
                        reasons=(
                            "Individual Shift Records CSV (CSV 2) is required to reconcile summaries.",
                        ),
                    )
                )
    elif not proposal.has_explicit_reporting_window:
        # Summaries require an explicit PT reporting window; withhold validation & speed bridge.
        has_any_summary_data = bool(
            proposal.parsed_bundle.parsed_driver_summaries or proposal.hub_summaries
        )
        for p_row in proposal.parsed_bundle.parsed_driver_summaries:
            skey = p_row.source_identity_key
            if skey in skipped_keys:
                driver_validations.append(
                    DriverValidationStatus(
                        source_identity_key=skey,
                        driver_label=p_row.source_driver_name,
                        validation_result=SummaryValidationResult.SKIPPED,
                        resolved_identity=None,
                        speed_bridge_eligible=False,
                        reasons=("Skipped row.",),
                    )
                )
            else:
                driver_validations.append(
                    DriverValidationStatus(
                        source_identity_key=skey,
                        driver_label=p_row.source_driver_name,
                        validation_result=SummaryValidationResult.UNVALIDATED,
                        resolved_identity=proposal.resolved_identities_by_source_key.get(
                            skey
                        ),
                        speed_bridge_eligible=False,
                        reasons=(
                            "Explicit PT reporting window is required to validate CSV 1 summary and speed bridge.",
                        ),
                    )
                )
        if has_any_summary_data:
            summary_source = (
                CsvFileKind.DRIVER_SUMMARY
                if proposal.parsed_bundle.parsed_driver_summaries
                else CsvFileKind.HUB_SUMMARY
            )
            summary_fname = (
                csv1_default_filename
                if summary_source is CsvFileKind.DRIVER_SUMMARY
                else csv3_default_filename
            )
            reconciliation_issues.append(
                PreviewIssue(
                    issue_id=_make_proposal_issue_id(
                        PreviewSeverity.YELLOW,
                        "SUMMARY_REPORTING_WINDOW_MISSING",
                        summary_fname,
                        1,
                    ),
                    severity=PreviewSeverity.YELLOW,
                    code="SUMMARY_REPORTING_WINDOW_MISSING",
                    filename=summary_fname,
                    physical_row=1,
                    field_name="reporting_window",
                    reason=(
                        "Summary CSV uploaded without an explicit PT reporting window; "
                        "summary reconciliation and CSV 1 speed bridging are withheld."
                    ),
                    remedy="Select the explicit PT export reporting window or acknowledge yellow review.",
                    source=summary_source,
                )
            )
    else:
        assert proposal.selected_window is not None
        selected_window = proposal.selected_window

        # Reconcile CSV 1 driver summaries against accepted CSV 2 overlay.
        for summary in proposal.driver_summaries:
            skey = summary.source_identity_key
            parsed_c1 = parsed_c1_by_key.get(skey)
            c1_filename = (
                parsed_c1.source_filename
                if parsed_c1 is not None
                else csv1_default_filename
            )
            c1_row_num = parsed_c1.physical_row if parsed_c1 is not None else None

            if skey in skipped_keys:
                reconciled_driver_summaries.append(
                    replace(
                        summary,
                        validation_result=SummaryValidationResult.SKIPPED,
                        covered_row_fingerprint=None,
                    )
                )
                driver_validations.append(
                    DriverValidationStatus(
                        source_identity_key=skey,
                        driver_label=summary.source_driver_name,
                        validation_result=SummaryValidationResult.SKIPPED,
                        resolved_identity=None,
                        speed_bridge_eligible=False,
                        reasons=("Driver skipped.",),
                    )
                )
                if summary.total_shifts_worked > 0 or summary.total_drive_seconds > 0:
                    reconciliation_issues.append(
                        PreviewIssue(
                            issue_id=_make_proposal_issue_id(
                                PreviewSeverity.YELLOW,
                                "SKIPPED_DRIVER_SUMMARY_IMPACT",
                                c1_filename,
                                c1_row_num,
                                skey,
                            ),
                            severity=PreviewSeverity.YELLOW,
                            code="SKIPPED_DRIVER_SUMMARY_IMPACT",
                            filename=c1_filename,
                            physical_row=c1_row_num,
                            field_name="total_shifts_worked",
                            driver_or_shift_alias=summary.source_driver_name,
                            reason=(
                                f"Skipping '{summary.source_driver_name}' excludes "
                                f"{summary.total_shifts_worked} shift(s) "
                                f"({format_seconds_hm(summary.total_drive_seconds)}) "
                                "from accepted totals compared to CSV 1."
                            ),
                            remedy=(
                                "Acknowledge excluded driver impact or map/archive the "
                                "driver instead of skipping."
                            ),
                            expected_value=str(summary.total_shifts_worked),
                            computed_value="0",
                            delta_value=f"-{summary.total_shifts_worked}",
                            unit="count",
                            source=CsvFileKind.DRIVER_SUMMARY,
                        )
                    )
                continue

            if summary.resolved_identity is None:
                reconciled_driver_summaries.append(
                    replace(
                        summary,
                        validation_result=SummaryValidationResult.UNVALIDATED,
                        covered_row_fingerprint=None,
                    )
                )
                driver_validations.append(
                    DriverValidationStatus(
                        source_identity_key=skey,
                        driver_label=summary.source_driver_name,
                        validation_result=SummaryValidationResult.UNVALIDATED,
                        resolved_identity=None,
                        speed_bridge_eligible=False,
                        reasons=("Driver identity is unresolved.",),
                    )
                )
                continue

            comp = compare_driver_summary(
                summary,
                accepted_in_window,
                window=selected_window,
                filename=c1_filename,
            )
            reconciled_driver_summaries.append(comp.updated_summary)
            driver_validations.append(comp.status)
            for c_issue in comp.issues:
                remedy = c_issue.remedy
                if remedy is None and c_issue.severity is PreviewSeverity.YELLOW:
                    remedy = (
                        "CSV 2 shift records take precedence; verify CSV 1 export or "
                        "acknowledge yellow review."
                    )
                reconciliation_issues.append(
                    replace(
                        c_issue,
                        physical_row=c_issue.physical_row or c1_row_num,
                        remedy=remedy,
                    )
                )

        # Reconcile CSV 3 hub summaries against accepted CSV 2 overlay (never alters CSV 2/CSV 1).
        if proposal.hub_summaries:
            hub_comp = compare_hub_summaries(
                proposal.hub_summaries,
                accepted_in_window,
                window=selected_window,
                filename=csv3_default_filename,
            )
            reconciled_hub_summaries = list(hub_comp.hub_summaries)
            for h_issue in hub_comp.issues:
                remedy = h_issue.remedy
                if remedy is None and h_issue.severity is PreviewSeverity.YELLOW:
                    remedy = (
                        "CSV 2 shift records take precedence; verify CSV 3 hub export or "
                        "acknowledge yellow review."
                    )
                reconciliation_issues.append(
                    replace(
                        h_issue,
                        physical_row=_extract_csv3_physical_row(h_issue),
                        remedy=remedy,
                    )
                )

    # Resolve per-driver speeding provenance (including validated CSV 1 bridge) across ALL
    # drivers in `accepted_in_window`, and emit Yellow issues for touched drivers whose
    # accepted shifts cannot produce `EXACT_SHIFT` (missing or zero total tracked duration).
    shifts_by_driver_key: dict[str, list[SamsaraShiftRecordDTO]] = defaultdict(list)
    for shift in accepted_in_window:
        shifts_by_driver_key[shift.driver_identity.canonical_key].append(shift)

    summaries_by_driver_key: dict[str, list[SamsaraDriverSummaryDTO]] = defaultdict(
        list
    )
    for summary in reconciled_driver_summaries:
        if summary.resolved_identity is not None:
            summaries_by_driver_key[summary.resolved_identity.canonical_key].append(
                summary
            )
    # Only allow CSV 1 speed bridging when exactly one reconciled CSV 1 row maps to the driver.
    summary_by_driver_key: dict[str, SamsaraDriverSummaryDTO] = {
        d_key: rows[0]
        for d_key, rows in summaries_by_driver_key.items()
        if len(rows) == 1
    }

    driver_safety_by_key: dict[str, DriverSafetySummaryDTO] = {}
    replaced_driver_keys: set[str] = set()
    speed_denominator_issues: list[PreviewIssue] = []

    for driver_key in sorted(shifts_by_driver_key.keys()):
        d_shifts = tuple(shifts_by_driver_key[driver_key])
        d_summary = (
            summary_by_driver_key.get(driver_key)
            if proposal.has_explicit_reporting_window
            else None
        )
        d_window = (
            proposal.selected_window
            if proposal.has_explicit_reporting_window
            else proposal.covered_window
        )
        safety = resolve_driver_speeding(
            d_shifts,
            window=d_window,
            driver_summary=d_summary,
        )
        driver_safety_by_key[driver_key] = safety

        if (
            driver_key not in touched_driver_keys
            or not d_shifts
            or safety.provenance is SpeedingProvenance.EXACT_SHIFT
        ):
            continue

        replaced_driver_keys.add(driver_key)
        total_n = len(d_shifts)
        missing_tracked = sum(1 for s in d_shifts if s.speed_tracked_seconds is None)
        positive_tracked_n = sum(
            1
            for s in d_shifts
            if s.speed_tracked_seconds is not None and s.speed_tracked_seconds > 0
        )
        untracked_n = (
            missing_tracked if missing_tracked > 0 else total_n - positive_tracked_n
        )
        driver_label = d_shifts[0].driver_identity.display_label
        coord = first_untracked_coord_by_driver_key.get(driver_key)
        issue_fname = coord[0] if coord is not None else "(existing)"
        issue_row = coord[1] if coord is not None else None
        gap_desc = (
            f"Missing speed-tracked driving duration on {missing_tracked}/{total_n} accepted shift(s)"
            if missing_tracked > 0
            else f"Zero total speed-tracked driving duration across {total_n} accepted shift(s)"
        )

        if safety.provenance is SpeedingProvenance.VALIDATED_CSV1_BRIDGE:
            assert d_summary is not None
            assert d_summary.pooled_speeding_pct is not None
            speed_denominator_issues.append(
                PreviewIssue(
                    issue_id=_make_proposal_issue_id(
                        PreviewSeverity.YELLOW,
                        "MISSING_SPEED_TRACKED_DENOMINATOR_BRIDGED",
                        issue_fname,
                        issue_row,
                        driver_key,
                    ),
                    severity=PreviewSeverity.YELLOW,
                    code="MISSING_SPEED_TRACKED_DENOMINATOR_BRIDGED",
                    filename=issue_fname,
                    physical_row=issue_row,
                    field_name="Speed-tracked driving duration (HH:MM)",
                    driver_or_shift_alias=driver_label,
                    reason=(
                        f"{gap_desc} for '{driver_label}'; usable Validated Summary "
                        f"(CSV 1) bridge available ({d_summary.pooled_speeding_pct}%), "
                        "yellow acknowledgement still required."
                    ),
                    remedy=(
                        "Re-export CSV 2 with 'Speed-tracked driving duration (HH:MM)' "
                        "or acknowledge yellow review to use Validated Summary (CSV 1)."
                    ),
                    expected_value=f"{total_n}/{total_n} tracked",
                    computed_value=(
                        f"{positive_tracked_n}/{total_n} tracked "
                        f"(Validated Summary CSV 1 bridge: {d_summary.pooled_speeding_pct}%)"
                    ),
                    delta_value=f"-{untracked_n}",
                    unit="shifts",
                    source=CsvFileKind.SHIFT_RECORDS,
                )
            )
        else:
            speed_denominator_issues.append(
                PreviewIssue(
                    issue_id=_make_proposal_issue_id(
                        PreviewSeverity.YELLOW,
                        "MISSING_SPEED_TRACKED_DENOMINATOR_UNAVAILABLE",
                        issue_fname,
                        issue_row,
                        driver_key,
                    ),
                    severity=PreviewSeverity.YELLOW,
                    code="MISSING_SPEED_TRACKED_DENOMINATOR_UNAVAILABLE",
                    filename=issue_fname,
                    physical_row=issue_row,
                    field_name="Speed-tracked driving duration (HH:MM)",
                    driver_or_shift_alias=driver_label,
                    reason=(
                        f"{gap_desc} for '{driver_label}'; no usable CSV 1 bridge "
                        f"({SPEEDING_UNAVAILABLE_LABEL})."
                    ),
                    remedy=(
                        "Re-export CSV 2 with 'Speed-tracked driving duration (HH:MM)' "
                        "or acknowledge yellow review (pooled speeding % will remain unavailable)."
                    ),
                    expected_value=f"{total_n}/{total_n} tracked",
                    computed_value=(
                        f"{positive_tracked_n}/{total_n} tracked ({SPEEDING_UNAVAILABLE_LABEL})"
                    ),
                    delta_value=f"-{untracked_n}",
                    unit="shifts",
                    source=CsvFileKind.SHIFT_RECORDS,
                )
            )

    # Pair UPDATE diffs 1-to-1 with HISTORICAL_SHIFT_MODIFIED issues and suppress raw
    # MISSING_SPEED_TRACKED_DENOMINATOR issues ONLY when skipped or replaced above.
    update_diffs = [
        d
        for d in proposal.shift_match.diffs
        if d.operation is ShiftDiffOperation.UPDATE
    ]
    update_idx = 0
    issues: list[PreviewIssue] = []
    for base_issue in proposal.issues:
        if (
            base_issue.code == "MISSING_SPEED_TRACKED_DENOMINATOR"
            and base_issue.physical_row is not None
        ):
            coord_key = (base_issue.filename, base_issue.physical_row)
            if (
                coord_key in skipped_missing_coords
                or resolved_missing_coord_to_driver_key.get(coord_key)
                in replaced_driver_keys
            ):
                continue
        if base_issue.code == "HISTORICAL_SHIFT_MODIFIED" and update_idx < len(
            update_diffs
        ):
            issues.append(
                _enrich_historical_shift_modified_issue(
                    base_issue, update_diffs[update_idx]
                )
            )
            update_idx += 1
            continue
        issues.append(base_issue)

    issues.extend(reconciliation_issues)
    issues.extend(speed_denominator_issues)

    final_issues = _dedup_issues(issues)
    red_count = sum(1 for i in final_issues if i.severity is PreviewSeverity.RED)
    yellow_count = sum(1 for i in final_issues if i.severity is PreviewSeverity.YELLOW)
    green_blue_count = sum(
        1 for i in final_issues if i.severity is PreviewSeverity.GREEN_BLUE
    )
    highest_severity: PreviewSeverity | None = None
    if red_count > 0:
        highest_severity = PreviewSeverity.RED
    elif yellow_count > 0:
        highest_severity = PreviewSeverity.YELLOW
    elif green_blue_count > 0:
        highest_severity = PreviewSeverity.GREEN_BLUE

    return ReconciledImportProposal(
        proposal=proposal,
        accepted_shifts_all=accepted_all,
        accepted_shifts_in_window=accepted_in_window,
        hub_productivity=hub_productivity,
        hub_safety=hub_safety,
        driver_summaries=tuple(reconciled_driver_summaries),
        driver_validations=tuple(driver_validations),
        driver_safety_by_key=MappingProxyType(driver_safety_by_key),
        hub_summaries=tuple(reconciled_hub_summaries),
        issues=final_issues,
        red_count=red_count,
        yellow_count=yellow_count,
        green_blue_count=green_blue_count,
        highest_severity=highest_severity,
    )


async def resolve_and_reconcile_import_proposal_in_session(
    session: AsyncSession,
    uploads: Sequence[RawCsvUpload],
    *,
    auth_context: AuthContext | None,
    selected_window: DateWindow | None = None,
    identity_decisions: Sequence[IdentityDecision] = (),
    shift_match_decisions: Sequence[ShiftMatchDecision] = (),
    limits: CsvImportLimits | None = None,
    extra_aliases: Mapping[str, str] | None = None,
    policy: PerformancePolicyConfig | None = None,
) -> ReconciledImportProposal:
    """Resolves and reconciles 1..N Samsara CSV uploads read-only inside `session`.

    Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL and performs zero writes.
    """
    ctx = require_explicit_manager(auth_context)
    proposal = await resolve_import_proposal_in_session(
        session,
        uploads,
        auth_context=ctx,
        selected_window=selected_window,
        identity_decisions=identity_decisions,
        shift_match_decisions=shift_match_decisions,
        limits=limits,
        extra_aliases=extra_aliases,
    )
    eff_policy = (
        policy
        if policy is not None
        else await get_performance_policy_in_session(
            session, auth_context=ctx, seed_defaults=False
        )
    )
    return reconcile_import_proposal(proposal, policy=eff_policy)


async def resolve_and_reconcile_import_proposal(
    uploads: Sequence[RawCsvUpload],
    *,
    auth_context: AuthContext | None,
    selected_window: DateWindow | None = None,
    identity_decisions: Sequence[IdentityDecision] = (),
    shift_match_decisions: Sequence[ShiftMatchDecision] = (),
    limits: CsvImportLimits | None = None,
    extra_aliases: Mapping[str, str] | None = None,
    policy: PerformancePolicyConfig | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> ReconciledImportProposal:
    """Standalone read-only wrapper around `resolve_and_reconcile_import_proposal_in_session`.

    Enforces `require_explicit_manager(auth_context)` BEFORE opening any DB session.
    """
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> ReconciledImportProposal:
        return await resolve_and_reconcile_import_proposal_in_session(
            db,
            uploads,
            auth_context=ctx,
            selected_window=selected_window,
            identity_decisions=identity_decisions,
            shift_match_decisions=shift_match_decisions,
            limits=limits,
            extra_aliases=extra_aliases,
            policy=policy,
        )

    return await run_import_read_session(
        _op,
        session=session,
        session_factory=session_factory,
    )
