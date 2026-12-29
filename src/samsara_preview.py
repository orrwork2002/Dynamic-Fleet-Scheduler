"""Read-only Samsara import proposal resolution, reconciliation, and D-014h preview binding (Task 25).

Combines the pure CSV parser/matcher (`src/samsara_csv.py`), pure performance
calculation engine (`src/performance_engine.py`), read-only reference loader
(`src/samsara_import_store.py`), ranking store (`src/ranking_store.py`), and shadow
comparison helpers (`src/scorecard_comparison.py`) to build a complete, actor-bound,
strictly read-only `ImportPreviewResult`:
- Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
- Performs ZERO database writes (no roster, mapping, archived driver, shift, batch,
  ranking snapshot, or default-seed mutations).
- Reuses `parse_samsara_uploads`, `filter_shifts_by_window`, `classify_driver_identities`,
  `match_and_diff_shifts`, `compute_batch_source_digest`, `reduce_productivity`,
  `reduce_attendance`, `resolve_driver_speeding`, `resolve_hub_speeding`,
  `build_scorecard_metric_inputs`, `compare_driver_summary`, `compare_hub_summaries`,
  `load_ranking_inputs_in_session`, `evaluate_driver_rankings`,
  `build_ranking_impact_entries`, and `build_ranking_consent_binding_payload` directly.
- Overlays accepted inserts/updates and validated CSV 1 summaries in memory, classifies
  all three severity tiers (`RED`, `YELLOW`, `GREEN_BLUE`), computes before/after ranking
  impact in both `legacy` and `scorecard` modes, and binds every D-014h input into a
  deterministic SHA-256 `preview_fingerprint`.

Zero `streamlit` imports. Transactional commits belong strictly to Task 26.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from types import MappingProxyType

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import AuthContext, format_manager_actor, require_explicit_manager
from src.database import DriverProfileORM, PerformanceExceptionORM
from src.models import DriverProfile, get_hub_today, normalize_driver_name
from src.performance_engine import (
    PT_TZ,
    SPEEDING_UNAVAILABLE_LABEL,
    build_scorecard_metric_inputs,
    compare_driver_summary,
    compare_hub_summaries,
    filter_shifts_in_window,
    format_seconds_hm,
    reduce_attendance,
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
    IdentityCandidate,
    IdentityDecision,
    IdentityResolutionAction,
    ImportPreviewResult,
    PerformanceExceptionDTO,
    PerformancePolicyConfig,
    PreviewIssue,
    PreviewSeverity,
    RankingImpactEntry,
    SamsaraDriverSummaryDTO,
    SamsaraHubSummaryDTO,
    SamsaraShiftRecordDTO,
    ScorecardMetricInputsDTO,
    ShiftDiffOperation,
    ShiftDiffRecord,
    SpeedingProvenance,
    SummaryValidationResult,
)
from src.performance_store import (
    PerformanceDataBundle,
    get_performance_policy_in_session,
    load_approved_time_off_dates_in_session,
    load_performance_data_bundle_in_session,
)
from src.ranking_engine import DriverRankingSnapshot, evaluate_driver_rankings
from src.ranking_store import (
    RankingEvaluationInputs,
    load_ranking_inputs_in_session,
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
from src.schedule_ledger_store import (
    ResolvedAttendanceEvent,
    ScheduleAttendanceLedgerSnapshot,
    load_schedule_and_attendance_in_session,
)
from src.scorecard_comparison import (
    build_ranking_consent_binding_payload,
    build_ranking_impact_entries,
)

__all__ = [
    "CROSS_CHECK_ISSUE_CODES",
    "ISSUE_CODE_SAMSARA_ON_ABSENCE",
    "ISSUE_CODE_SCHEDULED_MISSING_SAMSARA",
    "SAMSARA_PREVIEW_RULE_VERSION",
    "ImportProposal",
    "ReconciledImportProposal",
    "SamsaraImportPreviewBundle",
    "build_samsara_import_preview",
    "build_samsara_import_preview_in_session",
    "reconcile_import_proposal",
    "resolve_and_reconcile_import_proposal",
    "resolve_and_reconcile_import_proposal_in_session",
    "resolve_import_proposal",
    "resolve_import_proposal_in_session",
]

SAMSARA_PREVIEW_RULE_VERSION: str = "samsara_import_preview.v1"
ISSUE_CODE_SAMSARA_ON_ABSENCE: str = "SAMSARA_SHIFT_ON_CALLED_OUT_OR_PTO_DAY"
ISSUE_CODE_SCHEDULED_MISSING_SAMSARA: str = "SCHEDULED_SHIFT_MISSING_SAMSARA"
CROSS_CHECK_ISSUE_CODES: frozenset[str] = frozenset(
    {
        ISSUE_CODE_SAMSARA_ON_ABSENCE,
        ISSUE_CODE_SCHEDULED_MISSING_SAMSARA,
    }
)
_NAME_TOKEN_RE: re.Pattern[str] = re.compile(r"[a-z0-9]+")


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


@dataclass(frozen=True)
class SamsaraImportPreviewBundle:
    """Complete read-only preview bundle pairing `ImportPreviewResult` with reconciliation state."""

    preview: ImportPreviewResult
    reconciled: ReconciledImportProposal
    as_of_date: date
    ranking_window: DateWindow
    before_legacy_snapshots: Mapping[str, DriverRankingSnapshot]
    after_legacy_snapshots: Mapping[str, DriverRankingSnapshot]
    before_scorecard_snapshots: Mapping[str, DriverRankingSnapshot]
    after_scorecard_snapshots: Mapping[str, DriverRankingSnapshot]


async def _load_exception_state_rows_in_session(
    session: AsyncSession,
    *,
    window: DateWindow,
) -> tuple[tuple[object, ...], ...]:
    """Loads O(1)-query scalar exception versions (incl. soft-deleted) with zero notes/PII."""
    rows = (
        await session.execute(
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
    return tuple(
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
        for r in rows
    )


def _build_after_import_scorecard_inputs(
    *,
    drivers: Sequence[DriverProfile],
    reconciled: ReconciledImportProposal,
    perf_bundle: PerformanceDataBundle,
    perf_policy: PerformancePolicyConfig,
    ranking_window: DateWindow,
    tardy_weight: float,
) -> dict[str, ScorecardMetricInputsDTO]:
    """Computes after-import `ScorecardMetricInputsDTO` in memory for active drivers only."""
    active_drivers = [
        drv for drv in drivers if str(drv.status or "").strip().lower() == "active"
    ]
    if not active_drivers:
        return {}

    after_shifts_in_rank_win = filter_shifts_in_window(
        reconciled.accepted_shifts_all, ranking_window
    )
    shifts_by_key: dict[str, list[SamsaraShiftRecordDTO]] = defaultdict(list)
    for shift in after_shifts_in_rank_win:
        shifts_by_key[shift.driver_identity.canonical_key].append(shift)

    excs_by_key: dict[str, list[PerformanceExceptionDTO]] = defaultdict(list)
    for exc in perf_bundle.current_exceptions:
        excs_by_key[exc.driver_identity.canonical_key].append(exc)

    # Overlay ONLY unambiguous `VALIDATED` CSV 1 summaries; NEVER mismatched/unvalidated.
    summaries_by_key: dict[str, SamsaraDriverSummaryDTO] = dict(
        perf_bundle.current_driver_summaries
    )
    if reconciled.proposal.has_explicit_reporting_window:
        grouped_c1: dict[str, list[SamsaraDriverSummaryDTO]] = defaultdict(list)
        for summary in reconciled.driver_summaries:
            if summary.resolved_identity is not None:
                grouped_c1[summary.resolved_identity.canonical_key].append(summary)
        for c_key, s_rows in grouped_c1.items():
            # Mirror post-commit `_resolve_latest_batch_summaries` (D-014h): once this batch
            # supplies ANY CSV 1 row for `c_key` in `ranking_window`, it becomes the latest
            # batch and attaches ONLY an unambiguous single VALIDATED summary; otherwise
            # (MISMATCHED, UNVALIDATED, SKIPPED, or >1 rows) any prior-batch bridge is withheld.
            window_rows = [s for s in s_rows if s.reporting_window == ranking_window]
            if not window_rows:
                continue
            if (
                len(window_rows) == 1
                and window_rows[0].validation_result
                is SummaryValidationResult.VALIDATED
            ):
                summaries_by_key[c_key] = window_rows[0]
            else:
                existing_sum = summaries_by_key.get(c_key)
                if (
                    existing_sum is not None
                    and existing_sum.reporting_window == ranking_window
                ):
                    summaries_by_key.pop(c_key, None)

    result: dict[str, ScorecardMetricInputsDTO] = {}
    for drv in active_drivers:
        ident = CanonicalDriverIdentity.for_scheduler(normalize_driver_name(drv.name))
        c_key = ident.canonical_key
        d_shifts = shifts_by_key.get(c_key, [])
        d_excs = excs_by_key.get(c_key, [])
        prod = reduce_productivity(
            d_shifts,
            exceptions=d_excs,
            policy=perf_policy,
            window=ranking_window,
        )
        att = reduce_attendance(
            ident,
            total_scheduled_shifts=perf_bundle.scheduled_counts_by_driver.get(c_key, 0),
            attendance_events=perf_bundle.attendance_events,
            exceptions=d_excs,
            swap_cancellations=perf_bundle.swap_cancellations,
            window=ranking_window,
            tardy_weight=tardy_weight,
        )
        safety = resolve_driver_speeding(
            d_shifts,
            window=ranking_window,
            driver_summary=summaries_by_key.get(c_key),
        )
        result[drv.name] = build_scorecard_metric_inputs(
            drv.name,
            prod,
            att,
            safety,
            policy=perf_policy,
        )
    return result


def _serialize_shift_diff_for_fingerprint(diff: ShiftDiffRecord) -> dict[str, object]:
    """Serializes a `ShiftDiffRecord` into canonical JSON-safe primitives (zero notes/addresses)."""
    after_payload: dict[str, object] | None = None
    if diff.after is not None:
        a = diff.after
        after_payload = {
            "driver_key": a.driver_identity.canonical_key,
            "shift_date": a.shift_date.isoformat(),
            "driving_seconds": a.driving_seconds,
            "break_seconds": a.break_seconds,
            "speeding_seconds": a.speeding_seconds,
            "on_duty_seconds": a.on_duty_seconds,
            "speed_tracked_seconds": a.speed_tracked_seconds,
            "on_duty_start_utc": (
                a.on_duty_start_utc.isoformat()
                if a.on_duty_start_utc is not None
                else None
            ),
            "first_drive_departure_utc": (
                a.first_drive_departure_utc.isoformat()
                if a.first_drive_departure_utc is not None
                else None
            ),
            "last_drive_return_utc": (
                a.last_drive_return_utc.isoformat()
                if a.last_drive_return_utc is not None
                else None
            ),
            "off_duty_utc": (
                a.off_duty_utc.isoformat() if a.off_duty_utc is not None else None
            ),
            "duty_record_incomplete": a.duty_record_incomplete,
            "quality_codes": [c.value for c in a.quality_codes],
            "samsara_shift_id": a.samsara_shift_id,
            "displayed_speeding_pct": (
                str(a.displayed_speeding_pct)
                if a.displayed_speeding_pct is not None
                else None
            ),
        }
    return {
        "logical_shift_key": diff.logical_shift_key,
        "operation": diff.operation.value,
        "shift_date": diff.shift_date.isoformat(),
        "driver_key": (
            diff.driver_identity.canonical_key
            if diff.driver_identity is not None
            else None
        ),
        "before_id": (diff.before.shift_record_id if diff.before is not None else None),
        "before_version": diff.before.version if diff.before is not None else None,
        "after": after_payload,
        "changed_fields": list(diff.changed_fields),
    }


def _name_tokens(raw_name: str) -> tuple[str, ...]:
    normalized = normalize_driver_name(raw_name).strip().lower()
    return tuple(_NAME_TOKEN_RE.findall(normalized))


def _source_name_relates_to_active_driver(
    source_name: str,
    *,
    active_name: str,
    active_lower: str,
    canonical_key: str,
    candidate: IdentityCandidate | None = None,
) -> bool:
    """Returns True if an upload row/candidate clearly corresponds to `active_name`."""
    if normalize_driver_name(source_name).strip().lower() == active_lower:
        return True
    if candidate is not None:
        if (
            candidate.suggested_identity is not None
            and candidate.suggested_identity.canonical_key == canonical_key
        ):
            return True
        if any(
            c.canonical_key == canonical_key for c in candidate.candidate_identities
        ):
            return True
    active_tokens = _name_tokens(active_name)
    src_tokens = _name_tokens(source_name)
    if not active_tokens or not src_tokens:
        return False
    if (
        len(src_tokens) >= len(active_tokens)
        and src_tokens[: len(active_tokens)] == active_tokens
    ):
        return True
    return (
        len(active_tokens) == len(src_tokens)
        and len(active_tokens) >= 2
        and len(active_tokens[0]) >= 3
        and src_tokens[0] == active_tokens[0]
        and all(
            a_tok.startswith(s_tok) or s_tok.startswith(a_tok)
            for a_tok, s_tok in zip(active_tokens[1:], src_tokens[1:], strict=True)
        )
    )


def _shift_row_pt_half_day(
    row: ParsedShiftRow,
    policy: PerformancePolicyConfig,
) -> str | None:
    """Classifies a CSV 2 shift row as Morning or Afternoon in PT against policy cutoff."""
    anchor_utc = row.on_duty_start_utc or row.first_drive_departure_utc
    if anchor_utc is None:
        return None
    local_time = anchor_utc.astimezone(PT_TZ).time()
    return "Morning" if local_time < policy.shift_midpoint_cutoff_time else "Afternoon"


def _format_sanitized_callout_label(event: ResolvedAttendanceEvent) -> str:
    """Formats a call-out event without ever exposing private notes or raw categories."""
    if event.record_id is None:
        return f"{event.base_shift} Grid Call-Out (Unexcused)"
    status_word = "Excused" if event.is_excused else "Unexcused"
    return f"{event.base_shift} Call-Out ({status_word})"


def _shift_order_key(shift_name: str) -> tuple[int, str]:
    lower = shift_name.strip().lower()
    if lower == "morning":
        return (0, shift_name)
    if lower == "afternoon":
        return (1, shift_name)
    return (2, shift_name)


def _evaluate_schedule_cross_checks(
    *,
    reconciled: ReconciledImportProposal,
    covered_ledger: ScheduleAttendanceLedgerSnapshot | None,
    approved_pto_by_driver_key: Mapping[str, frozenset[date]],
    active_driver_names_by_lower: Mapping[str, str],
    perf_policy: PerformancePolicyConfig,
    effective_as_of: date,
) -> tuple[PreviewIssue, ...]:
    """Evaluates read-only advisory D-015 Check 1 and Check 2 cross-check warnings.

    Strictly read-only and privacy-sanitized (never reads or emits attendance notes,
    coaching notes, street addresses, or unrelated drivers' PII).
    """
    proposal = reconciled.proposal
    covered_window = proposal.covered_window
    if (
        covered_ledger is None
        or covered_window is None
        or CsvFileKind.SHIFT_RECORDS not in proposal.file_kinds_present
        or not active_driver_names_by_lower
    ):
        return ()

    active_canonical_by_lower: dict[str, str] = {
        drv_lower: CanonicalDriverIdentity.for_scheduler(display_name).canonical_key
        for drv_lower, display_name in active_driver_names_by_lower.items()
    }
    active_canonical_keys: frozenset[str] = frozenset(
        active_canonical_by_lower.values()
    )

    # Index active drivers' call-outs by `(shift_date, drv_lower)` (Morning before Afternoon).
    callouts_by_date_driver: dict[tuple[date, str], list[ResolvedAttendanceEvent]] = (
        defaultdict(list)
    )
    for (cal_iso, drv_lower, _base_shift), ev in sorted(
        covered_ledger.callout_events_by_slot.items()
    ):
        if drv_lower not in active_driver_names_by_lower:
            continue
        callouts_by_date_driver[(date.fromisoformat(cal_iso), drv_lower)].append(ev)
    for ev_list in callouts_by_date_driver.values():
        ev_list.sort(key=lambda e: (_shift_order_key(e.base_shift), e.record_id or 0))

    skipped_keys = proposal.identity_classification.skipped_source_keys
    resolved_map = proposal.resolved_identities_by_source_key
    candidates_by_source_key: dict[str, IdentityCandidate] = {
        c.source_identity_key: c for c in proposal.identity_classification.candidates
    }

    # --- Check 1: Samsara driving activity on a called-out or Approved PTO day ---
    check1_issues: list[PreviewIssue] = []
    sorted_in_window_rows = sorted(
        proposal.in_window_shift_rows,
        key=lambda r: (r.shift_date, r.source_filename, r.physical_row),
    )
    for sh in sorted_in_window_rows:
        skey = sh.source_identity_key
        if skey in skipped_keys:
            continue
        ident = resolved_map.get(skey)
        if (
            ident is None
            or ident.kind is not DriverIdentityKind.SCHEDULER
            or ident.canonical_key not in active_canonical_keys
        ):
            continue
        drv_lower = normalize_driver_name(ident.display_label).strip().lower()
        driver_display = active_driver_names_by_lower.get(
            drv_lower, ident.display_label
        )
        callouts = callouts_by_date_driver.get((sh.shift_date, drv_lower), [])
        has_pto = sh.shift_date in approved_pto_by_driver_key.get(
            ident.canonical_key, frozenset()
        )
        if not callouts and not has_pto:
            continue

        attendance_parts = [_format_sanitized_callout_label(ev) for ev in callouts]
        if has_pto:
            attendance_parts.append("Approved Time-Off (PTO)")
        attendance_summary = " + ".join(attendance_parts)

        samsara_half_day = _shift_row_pt_half_day(sh, perf_policy)
        callout_shifts = tuple(dict.fromkeys(ev.base_shift for ev in callouts))
        if callouts and samsara_half_day in ("Morning", "Afternoon"):
            if samsara_half_day in callout_shifts:
                half_day_context = (
                    f"same half-day ({samsara_half_day} call-out vs. "
                    f"{samsara_half_day} Samsara shift)"
                )
            else:
                half_day_context = (
                    f"opposite half-day (called out {'/'.join(callout_shifts)}, "
                    f"drove {samsara_half_day})"
                )
        elif has_pto:
            shift_prefix = (
                f"{samsara_half_day} Samsara shift"
                if samsara_half_day is not None
                else "Samsara shift"
            )
            half_day_context = f"{shift_prefix} on Approved PTO day"
        else:
            half_day_context = (
                f"shift start time unavailable vs. {'/'.join(callout_shifts)} call-out"
            )

        drive_hm = format_seconds_hm(sh.driving_seconds)
        shift_desc = (
            f"{samsara_half_day} shift"
            if samsara_half_day is not None
            else "Samsara shift"
        )
        reason = (
            f"{driver_display} has a {shift_desc} ({drive_hm} driving) on "
            f"{sh.shift_date.isoformat()} despite {attendance_summary} — "
            f"{half_day_context}."
        )
        check1_issues.append(
            PreviewIssue(
                issue_id=_make_proposal_issue_id(
                    PreviewSeverity.YELLOW,
                    ISSUE_CODE_SAMSARA_ON_ABSENCE,
                    sh.source_filename,
                    sh.physical_row,
                    f"{ident.canonical_key}:{sh.shift_date.isoformat()}:{sh.samsara_shift_id or ''}",
                ),
                severity=PreviewSeverity.YELLOW,
                code=ISSUE_CODE_SAMSARA_ON_ABSENCE,
                filename=sh.source_filename,
                physical_row=sh.physical_row,
                field_name="Shift date (PT)",
                driver_or_shift_alias=driver_display,
                reason=reason,
                expected_value=attendance_summary,
                computed_value=f"{shift_desc} ({drive_hm} driving)",
                delta_value=sh.shift_date.isoformat(),
                unit="shift",
                source=CsvFileKind.SHIFT_RECORDS,
                remedy=(
                    "Verify the attendance ledger and shift record in Driver Scorecards "
                    "or Performance Exceptions before acknowledging (read-only advisory)."
                ),
            )
        )

    # --- Check 2: Past scheduled shift inside window missing Samsara activity ---
    accepted_driver_dates: set[tuple[str, date]] = {
        (sh.driver_identity.canonical_key, sh.shift_date)
        for sh in reconciled.accepted_shifts_in_window
    }

    skipped_rows = [
        sh
        for sh in proposal.in_window_shift_rows
        if sh.source_identity_key in skipped_keys
    ]
    unresolved_candidates = [
        cand
        for cand in proposal.identity_classification.candidates
        if cand.source_identity_key not in resolved_map
        and cand.source_identity_key not in skipped_keys
        and cand.shift_count > 0
    ]

    scheduled_shifts_by_date_driver: dict[tuple[date, str], list[str]] = defaultdict(
        list
    )
    for cal_iso, drv_lower, base_shift in sorted(covered_ledger.scheduled_slots.keys()):
        if drv_lower not in active_driver_names_by_lower:
            continue
        cal_dt = date.fromisoformat(cal_iso)
        if not covered_window.contains(cal_dt) or cal_dt >= effective_as_of:
            continue
        shift_list = scheduled_shifts_by_date_driver[(cal_dt, drv_lower)]
        if base_shift not in shift_list:
            shift_list.append(base_shift)

    check2_issues: list[PreviewIssue] = []
    for (cal_dt, drv_lower), raw_shifts in sorted(
        scheduled_shifts_by_date_driver.items()
    ):
        driver_display = active_driver_names_by_lower[drv_lower]
        canonical_key = active_canonical_by_lower[drv_lower]

        if (canonical_key, cal_dt) in accepted_driver_dates:
            continue
        if (cal_dt, drv_lower) in callouts_by_date_driver:
            continue
        if cal_dt in approved_pto_by_driver_key.get(canonical_key, frozenset()):
            continue

        shifts_sorted = sorted(raw_shifts, key=_shift_order_key)
        shifts_label = "/".join(shifts_sorted)

        has_skipped_rows = any(
            _source_name_relates_to_active_driver(
                sh.source_driver_name,
                active_name=driver_display,
                active_lower=drv_lower,
                canonical_key=canonical_key,
                candidate=candidates_by_source_key.get(sh.source_identity_key),
            )
            for sh in skipped_rows
        )
        has_unresolved_mapping = any(
            _source_name_relates_to_active_driver(
                cand.source_driver_name,
                active_name=driver_display,
                active_lower=drv_lower,
                canonical_key=canonical_key,
                candidate=cand,
            )
            for cand in unresolved_candidates
        )

        hint_sentences: list[str] = []
        if has_skipped_rows:
            hint_sentences.append(
                "Note: current upload contains skipped CSV row(s) for this driver."
            )
        if has_unresolved_mapping:
            hint_sentences.append(
                "Note: current upload contains an unresolved driver mapping candidate matching this driver."
            )

        reason_base = (
            f"{driver_display} was scheduled ({shifts_label}) on {cal_dt.isoformat()} "
            "with no accepted Samsara shift, Call-Out, or Approved PTO."
        )
        reason = (
            f"{reason_base} {' '.join(hint_sentences)}"
            if hint_sentences
            else reason_base
        )

        if has_unresolved_mapping:
            remedy = (
                "Resolve the unmatched driver mapping above or verify attendance in "
                "Driver Scorecards / Performance Exceptions before acknowledging "
                "(read-only advisory)."
            )
        elif has_skipped_rows:
            remedy = (
                "Review skipped CSV rows or verify attendance in Driver Scorecards / "
                "Performance Exceptions before acknowledging (read-only advisory)."
            )
        else:
            remedy = (
                "Verify whether the driver missed the shift, drove under an unmapped "
                "profile, or needs a call-out / exception entry before acknowledging "
                "(read-only advisory)."
            )

        check2_issues.append(
            PreviewIssue(
                issue_id=_make_proposal_issue_id(
                    PreviewSeverity.YELLOW,
                    ISSUE_CODE_SCHEDULED_MISSING_SAMSARA,
                    "(batch)",
                    None,
                    f"{canonical_key}:{cal_dt.isoformat()}",
                ),
                severity=PreviewSeverity.YELLOW,
                code=ISSUE_CODE_SCHEDULED_MISSING_SAMSARA,
                filename="(batch)",
                physical_row=None,
                field_name="Shift date (PT)",
                driver_or_shift_alias=driver_display,
                reason=reason,
                expected_value=f"Scheduled ({shifts_label}) on {cal_dt.isoformat()}",
                computed_value="0 accepted Samsara shifts (no Call-Out / Approved PTO)",
                delta_value=cal_dt.isoformat(),
                unit="shift",
                source=CsvFileKind.SHIFT_RECORDS,
                remedy=remedy,
            )
        )

    return tuple(check1_issues) + tuple(check2_issues)


def _with_additional_preview_issues(
    reconciled: ReconciledImportProposal,
    extra_issues: Sequence[PreviewIssue],
) -> ReconciledImportProposal:
    """Returns a `ReconciledImportProposal` merging `extra_issues` with recomputed counts."""
    if not extra_issues:
        return reconciled
    merged = _dedup_issues((*reconciled.issues, *extra_issues))
    red_count = sum(1 for i in merged if i.severity is PreviewSeverity.RED)
    yellow_count = sum(1 for i in merged if i.severity is PreviewSeverity.YELLOW)
    green_blue_count = sum(
        1 for i in merged if i.severity is PreviewSeverity.GREEN_BLUE
    )
    highest: PreviewSeverity | None = None
    if red_count > 0:
        highest = PreviewSeverity.RED
    elif yellow_count > 0:
        highest = PreviewSeverity.YELLOW
    elif green_blue_count > 0:
        highest = PreviewSeverity.GREEN_BLUE
    return replace(
        reconciled,
        issues=merged,
        red_count=red_count,
        yellow_count=yellow_count,
        green_blue_count=green_blue_count,
        highest_severity=highest,
    )


def _compute_import_preview_fingerprint(
    *,
    rule_version: str,
    actor: str,
    reconciled: ReconciledImportProposal,
    ranking_inputs: RankingEvaluationInputs,
    drivers: Sequence[DriverProfile],
    perf_bundle: PerformanceDataBundle,
    exception_state_rows: Sequence[tuple[object, ...]],
    ranking_impact: Sequence[RankingImpactEntry],
    covered_ledger: ScheduleAttendanceLedgerSnapshot | None = None,
    approved_pto_by_driver_key: Mapping[str, frozenset[date]] | None = None,
    active_driver_names_by_lower: Mapping[str, str] | None = None,
) -> str:
    """Computes the deterministic D-014h SHA-256 preview fingerprint (zero PII/notes/addresses)."""
    proposal = reconciled.proposal
    ref = proposal.reference_state

    def _ser_window(win: DateWindow | None) -> dict[str, str] | None:
        if win is None:
            return None
        return {
            "start_date": win.start_date.isoformat(),
            "end_date": win.end_date.isoformat(),
        }

    ranking_binding = build_ranking_consent_binding_payload(
        policy=ranking_inputs.policy,
        metrics=ranking_inputs.metrics,
        custom_values=ranking_inputs.custom_values,
        overrides=ranking_inputs.overrides,
        drivers=drivers,
        attendance_by_driver=ranking_inputs.attendance_by_driver,
        impact_entries=ranking_impact,
    )

    payload: dict[str, object] = {
        "rule_version": rule_version,
        "actor": actor,
        "source_digest": proposal.source_digest,
        "file_kinds_present": [k.value for k in proposal.file_kinds_present],
        "selected_window": _ser_window(proposal.selected_window),
        "covered_window": _ser_window(proposal.covered_window),
        "as_of_date": ranking_inputs.as_of_date.isoformat(),
        "ranking_window": _ser_window(ranking_inputs.window),
        "identity_decisions": sorted(
            [
                [
                    d.source_identity_key,
                    d.action.value,
                    d.target_scheduler_driver_name,
                    d.archived_driver_id,
                    d.archived_display_label,
                    d.external_samsara_id,
                ]
                for d in proposal.identity_decisions
            ],
            key=lambda item: str(item[0]),
        ),
        "shift_match_decisions": sorted(
            [
                [d.incoming_row_key, d.action, d.target_logical_shift_key]
                for d in proposal.shift_match_decisions
            ],
            key=lambda item: str(item[0]),
        ),
        "resolved_identities": [
            [
                skey,
                ident.canonical_key,
                ident.kind.value,
                ident.scheduler_driver_name,
                ident.archived_driver_id,
                ident.external_samsara_id,
            ]
            for skey, ident in sorted(
                proposal.resolved_identities_by_source_key.items()
            )
        ],
        "skipped_source_keys": sorted(
            proposal.identity_classification.skipped_source_keys
        ),
        "provisional_archived_keys": [
            [
                skey,
                ident.canonical_key,
                ident.display_label,
                ident.external_samsara_id,
            ]
            for skey, ident in sorted(
                proposal.provisional_archived_identities_by_source_key.items()
            )
        ],
        "shift_diffs": [
            _serialize_shift_diff_for_fingerprint(d) for d in proposal.shift_match.diffs
        ],
        "existing_shift_versions": sorted(
            [
                [
                    s.shift_record_id,
                    s.natural_shift_key,
                    s.samsara_shift_id,
                    s.version,
                    s.source_import_batch_id,
                    s.last_updated_batch_id,
                ]
                for s in ref.existing_shifts
            ],
            key=lambda item: (
                item[0] if isinstance(item[0], int) else -1,
                str(item[1]),
            ),
        ),
        "existing_mapping_versions": sorted(
            [
                [
                    m.mapping_id,
                    m.source_key,
                    m.samsara_driver_id,
                    m.scheduler_driver_name,
                    m.archived_driver_id,
                    m.version,
                ]
                for m in perf_bundle.mappings
            ],
            key=lambda item: (item[0], str(item[1])),
        ),
        "existing_archived_drivers": [
            [a.archived_driver_id, a.display_label, a.external_samsara_id]
            for a in sorted(
                ref.archived_drivers,
                key=lambda item: item.archived_driver_id,
            )
        ],
        "committed_batches": [
            [
                b.batch_id,
                b.version,
                b.content_set_digest,
                b.window.start_date.isoformat(),
                b.window.end_date.isoformat(),
            ]
            for b in sorted(
                ref.committed_batches,
                key=lambda item: item.batch_id,
            )
        ],
        "inactive_roster_names": sorted(ref.inactive_scheduler_names),
        "ranking_binding": ranking_binding,
        "verified_attendance_events": sorted(
            [
                [
                    ev.event_kind,
                    ev.record_id,
                    ev.driver_identity.canonical_key,
                    ev.shift_date.isoformat(),
                    ev.is_excused,
                    ev.incident_category,
                    ev.scheduled_vehicle_id,
                    ev.scheduled_shift_key,
                    ev.minutes_late,
                    ev.notice_minutes,
                ]
                for ev in perf_bundle.attendance_events
            ],
            key=lambda item: (
                str(item[0]),
                str(item[3]),
                str(item[2]),
                item[1] if isinstance(item[1], int) else -1,
            ),
        ),
        "exception_state_rows": [list(row) for row in exception_state_rows],
        "scorecard_data_state": {
            "shift_rows": (
                [list(row) for row in ranking_inputs.scorecard_data_state.shift_rows]
                if ranking_inputs.scorecard_data_state is not None
                else []
            ),
            "exception_rows": (
                [
                    list(row)
                    for row in ranking_inputs.scorecard_data_state.exception_rows
                ]
                if ranking_inputs.scorecard_data_state is not None
                else []
            ),
            "driver_summary_rows": (
                [
                    list(row)
                    for row in ranking_inputs.scorecard_data_state.driver_summary_rows
                ]
                if ranking_inputs.scorecard_data_state is not None
                else []
            ),
        },
        "issues": [
            [
                i.issue_id,
                i.severity.value,
                i.code,
                i.filename,
                i.physical_row,
                i.field_name,
                i.source.value if i.source is not None else None,
            ]
            for i in reconciled.issues
        ],
        "driver_validations": sorted(
            [
                [
                    v.source_identity_key,
                    v.validation_result.value,
                    (
                        v.resolved_identity.canonical_key
                        if v.resolved_identity is not None
                        else None
                    ),
                    v.speed_bridge_eligible,
                ]
                for v in reconciled.driver_validations
            ],
            key=lambda item: str(item[0]),
        ),
        "driver_summary_fingerprints": sorted(
            [
                [
                    s.source_identity_key,
                    s.validation_result.value,
                    s.covered_row_fingerprint,
                ]
                for s in reconciled.driver_summaries
            ],
            key=lambda item: str(item[0]),
        ),
        "hub_summaries": [
            [
                h.metric_name,
                h.value_text,
                h.unit,
                h.validation_result.value,
                str(h.validation_delta) if h.validation_delta is not None else None,
            ]
            for h in reconciled.hub_summaries
        ],
        "schedule_cross_check_state": {
            "scheduled_slots": (
                sorted(
                    [
                        [cal_iso, drv_lower, base_shift]
                        for (
                            cal_iso,
                            drv_lower,
                            base_shift,
                        ) in covered_ledger.scheduled_slots
                        if active_driver_names_by_lower is None
                        or drv_lower in active_driver_names_by_lower
                    ]
                )
                if covered_ledger is not None
                else []
            ),
            "callout_events": (
                sorted(
                    [
                        [
                            cal_iso,
                            drv_lower,
                            base_shift,
                            ev.record_id,
                            ev.is_excused,
                            ev.incident_category,
                        ]
                        for (
                            cal_iso,
                            drv_lower,
                            base_shift,
                        ), ev in covered_ledger.callout_events_by_slot.items()
                        if active_driver_names_by_lower is None
                        or drv_lower in active_driver_names_by_lower
                    ],
                    key=lambda item: (
                        str(item[0]),
                        str(item[1]),
                        str(item[2]),
                        item[3] if isinstance(item[3], int) else -1,
                    ),
                )
                if covered_ledger is not None
                else []
            ),
            "approved_pto_dates": (
                [
                    [d_key, sorted(dt.isoformat() for dt in dates)]
                    for d_key, dates in sorted(approved_pto_by_driver_key.items())
                    if active_driver_names_by_lower is None
                    or d_key
                    in {
                        CanonicalDriverIdentity.for_scheduler(name).canonical_key
                        for name in active_driver_names_by_lower.values()
                    }
                ]
                if approved_pto_by_driver_key is not None
                else []
            ),
            "cross_check_issue_ids": [
                i.issue_id
                for i in reconciled.issues
                if i.code in CROSS_CHECK_ISSUE_CODES
            ],
        },
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


async def build_samsara_import_preview_in_session(
    session: AsyncSession,
    uploads: Sequence[RawCsvUpload],
    *,
    auth_context: AuthContext | None,
    selected_window: DateWindow | None = None,
    identity_decisions: Sequence[IdentityDecision] = (),
    shift_match_decisions: Sequence[ShiftMatchDecision] = (),
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    limits: CsvImportLimits | None = None,
    extra_aliases: Mapping[str, str] | None = None,
) -> SamsaraImportPreviewBundle:
    """Builds the full read-only, actor-bound `ImportPreviewResult` inside ONE session.

    - Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
    - Performs ZERO database writes (`seed_defaults=False`).
    - Computes before/after rankings in both `legacy` and `scorecard` modes over the
      accepted shift & validated CSV 1 summary overlay.
    - Binds every D-014h input into a deterministic SHA-256 `preview_fingerprint`.
    """
    ctx = require_explicit_manager(auth_context)
    actor = format_manager_actor(ctx)
    if as_of_date is not None and (
        not isinstance(as_of_date, date) or isinstance(as_of_date, datetime)
    ):
        raise TypeError(
            f"as_of_date must be datetime.date or None, got {type(as_of_date).__name__}"
        )

    effective_as_of = as_of_date if as_of_date is not None else get_hub_today()

    # 1. Load roster (read-only) if caller did not supply explicit DriverProfile list.
    if drivers is None:
        roster_orm_rows = (
            (
                await session.execute(
                    select(DriverProfileORM).order_by(
                        DriverProfileORM.roster_order.asc(),
                        DriverProfileORM.name.asc(),
                    )
                )
            )
            .scalars()
            .all()
        )
        driver_list = [row.to_domain() for row in roster_orm_rows]
    else:
        driver_list = list(drivers)

    # 2. Load ranking inputs (before-import state, read-only, seed_defaults=False).
    ranking_inputs = await load_ranking_inputs_in_session(
        session,
        driver_list,
        auth_context=ctx,
        as_of_date=effective_as_of,
        seed_defaults=False,
        include_scorecard_inputs=True,
        include_scorecard_state=True,
    )
    perf_policy = ranking_inputs.policy.to_performance_policy()
    ranking_window = ranking_inputs.window

    # 3. Resolve & reconcile uploaded Samsara CSVs in memory against read-only reference state.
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
    reconciled = reconcile_import_proposal(proposal, policy=perf_policy)

    # 3b. Read-only D-015 schedule, call-out & Approved PTO cross-check over covered window.
    active_driver_names_by_lower: dict[str, str] = {}
    for drv in driver_list:
        if str(drv.status or "").strip().lower() == "active":
            norm_name = normalize_driver_name(drv.name).strip()
            if norm_name:
                active_driver_names_by_lower[norm_name.lower()] = norm_name

    covered_ledger: ScheduleAttendanceLedgerSnapshot | None = None
    approved_pto_by_driver_key: Mapping[str, frozenset[date]] = {}
    if (
        proposal.covered_window is not None
        and CsvFileKind.SHIFT_RECORDS in proposal.file_kinds_present
    ):
        covered_ledger = await load_schedule_and_attendance_in_session(
            session,
            start_date=proposal.covered_window.start_date,
            end_date=proposal.covered_window.end_date,
            auth_context=ctx,
        )
        approved_pto_by_driver_key = await load_approved_time_off_dates_in_session(
            session,
            window=proposal.covered_window,
            auth_context=ctx,
            scheduler_display_names=active_driver_names_by_lower,
        )
        cross_check_issues = _evaluate_schedule_cross_checks(
            reconciled=reconciled,
            covered_ledger=covered_ledger,
            approved_pto_by_driver_key=approved_pto_by_driver_key,
            active_driver_names_by_lower=active_driver_names_by_lower,
            perf_policy=perf_policy,
            effective_as_of=effective_as_of,
        )
        reconciled = _with_additional_preview_issues(reconciled, cross_check_issues)

    # 4. Load performance bundle for ranking_window (schedules, attendance, active exceptions,
    #    committed CSV 1 summaries, and all saved mappings with versions — strictly read-only).
    perf_bundle = await load_performance_data_bundle_in_session(
        session,
        window=ranking_window,
        auth_context=ctx,
        as_of_date=effective_as_of,
        include_previous_window=False,
        include_coaching_and_reviews=False,
        include_swap_cancellations=False,
        seed_defaults=False,
    )

    # Load scalar exception versions (including soft-deleted rows) over union of ranking
    # window and import covered window so any exception mutation invalidates the preview.
    if proposal.covered_window is not None:
        exc_union_window = DateWindow(
            start_date=min(
                ranking_window.start_date, proposal.covered_window.start_date
            ),
            end_date=max(ranking_window.end_date, proposal.covered_window.end_date),
        )
    else:
        exc_union_window = ranking_window
    exception_state_rows = await _load_exception_state_rows_in_session(
        session, window=exc_union_window
    )

    # 5. Evaluate before vs after rankings in BOTH `legacy` and `scorecard` modes.
    legacy_policy = replace(ranking_inputs.policy, use_scorecard_ranking_inputs=False)
    scorecard_policy = replace(ranking_inputs.policy, use_scorecard_ranking_inputs=True)

    before_legacy = evaluate_driver_rankings(
        driver_list,
        policy=legacy_policy,
        metrics=ranking_inputs.metrics,
        attendance_by_driver=ranking_inputs.attendance_by_driver,
        custom_values=ranking_inputs.custom_values,
        overrides=ranking_inputs.overrides,
        scorecard_inputs=None,
    )
    after_legacy = dict(before_legacy)

    before_scorecard = evaluate_driver_rankings(
        driver_list,
        policy=scorecard_policy,
        metrics=ranking_inputs.metrics,
        attendance_by_driver=ranking_inputs.attendance_by_driver,
        custom_values=ranking_inputs.custom_values,
        overrides=ranking_inputs.overrides,
        scorecard_inputs=ranking_inputs.scorecard_inputs,
    )
    after_scorecard_inputs = _build_after_import_scorecard_inputs(
        drivers=driver_list,
        reconciled=reconciled,
        perf_bundle=perf_bundle,
        perf_policy=perf_policy,
        ranking_window=ranking_window,
        tardy_weight=ranking_inputs.policy.tardy_weight,
    )
    after_scorecard = evaluate_driver_rankings(
        driver_list,
        policy=scorecard_policy,
        metrics=ranking_inputs.metrics,
        attendance_by_driver=ranking_inputs.attendance_by_driver,
        custom_values=ranking_inputs.custom_values,
        overrides=ranking_inputs.overrides,
        scorecard_inputs=after_scorecard_inputs,
    )

    legacy_impact = build_ranking_impact_entries(
        before_legacy, after_legacy, mode="legacy"
    )
    scorecard_impact = build_ranking_impact_entries(
        before_scorecard, after_scorecard, mode="scorecard"
    )
    ranking_impact = (*legacy_impact, *scorecard_impact)

    # 6. Compute deterministic D-014h preview fingerprint & assemble ImportPreviewResult.
    preview_fingerprint = _compute_import_preview_fingerprint(
        rule_version=SAMSARA_PREVIEW_RULE_VERSION,
        actor=actor,
        reconciled=reconciled,
        ranking_inputs=ranking_inputs,
        drivers=driver_list,
        perf_bundle=perf_bundle,
        exception_state_rows=exception_state_rows,
        ranking_impact=ranking_impact,
        covered_ledger=covered_ledger,
        approved_pto_by_driver_key=approved_pto_by_driver_key,
        active_driver_names_by_lower=active_driver_names_by_lower,
    )

    preview = ImportPreviewResult(
        issues=reconciled.issues,
        red_count=reconciled.red_count,
        yellow_count=reconciled.yellow_count,
        green_blue_count=reconciled.green_blue_count,
        highest_severity=reconciled.highest_severity,
        shift_diffs=proposal.shift_match.diffs,
        identity_candidates=proposal.identity_classification.candidates,
        ranking_impact=ranking_impact,
        driver_validations=reconciled.driver_validations,
        hub_summaries=reconciled.hub_summaries,
        covered_window=proposal.covered_window,
        preview_fingerprint=preview_fingerprint,
        source_digest=proposal.source_digest,
        actor=actor,
        rule_version=SAMSARA_PREVIEW_RULE_VERSION,
        file_kinds_present=proposal.file_kinds_present,
    )

    return SamsaraImportPreviewBundle(
        preview=preview,
        reconciled=reconciled,
        as_of_date=effective_as_of,
        ranking_window=ranking_window,
        before_legacy_snapshots=MappingProxyType(before_legacy),
        after_legacy_snapshots=MappingProxyType(after_legacy),
        before_scorecard_snapshots=MappingProxyType(before_scorecard),
        after_scorecard_snapshots=MappingProxyType(after_scorecard),
    )


async def build_samsara_import_preview(
    uploads: Sequence[RawCsvUpload],
    *,
    auth_context: AuthContext | None,
    selected_window: DateWindow | None = None,
    identity_decisions: Sequence[IdentityDecision] = (),
    shift_match_decisions: Sequence[ShiftMatchDecision] = (),
    drivers: Sequence[DriverProfile] | None = None,
    as_of_date: date | None = None,
    limits: CsvImportLimits | None = None,
    extra_aliases: Mapping[str, str] | None = None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> SamsaraImportPreviewBundle:
    """Standalone read-only wrapper around `build_samsara_import_preview_in_session`.

    Enforces `require_explicit_manager(auth_context)` BEFORE opening any DB session.
    """
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> SamsaraImportPreviewBundle:
        return await build_samsara_import_preview_in_session(
            db,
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

    return await run_import_read_session(
        _op,
        session=session,
        session_factory=session_factory,
    )
