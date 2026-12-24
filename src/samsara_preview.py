"""Read-only Samsara import proposal resolution (`D-014h`, Row 25a).

Combines the pure CSV parser/matcher (`src/samsara_csv.py`) with the read-only
reference loader (`src/samsara_import_store.py`) to resolve an uploaded batch of 1..N
Samsara CSV files into an immutable `ImportProposal`:
- Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
- Performs ZERO database writes (no roster, mapping, archived driver, shift, batch,
  ranking snapshot, or default-seed mutations).
- Reuses `parse_samsara_uploads`, `filter_shifts_by_window`, `classify_driver_identities`,
  `match_and_diff_shifts`, and `compute_batch_source_digest` directly with zero duplication.
- Detects duplicate and renamed re-uploads strictly by content SHA-256 (never filename).
- Flags summary-only uploads (missing CSV 2) without fabricating shift activity.

Zero `streamlit` imports. Accepted-row overlay & reconciliation belong to Row 25b, and
ranking impact & D-014h preview binding belong to Row 25c.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType

from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import AuthContext, format_manager_actor, require_explicit_manager
from src.performance_models import (
    CanonicalDriverIdentity,
    CsvFileKind,
    DateWindow,
    DriverIdentityKind,
    IdentityDecision,
    IdentityResolutionAction,
    PreviewIssue,
    PreviewSeverity,
    SamsaraDriverSummaryDTO,
    SamsaraHubSummaryDTO,
    SummaryValidationResult,
)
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
