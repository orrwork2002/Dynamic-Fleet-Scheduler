"""Manager-only Samsara CSV upload view (`src/ui/samsara_import_view.py`, Row 32a).

Enforces fail-closed server-side `require_explicit_manager(auth_context)` before
any DB query or UI render, loads the copyable export prompt verbatim from
`docs/SAMSARA_AI_EXPORT_PROMPT.md`, accepts 1..N CSV files in any order/filename
via a single dropzone, routes strictly by headers via `src/samsara_preview.py`,
clears all stale derived `samsara_*` session state whenever uploads or the
reporting window change, and never persists raw uploaded CSV bytes.

Owns `samsara_*` widget/session keys exclusively. Zero `sqlalchemy` or
`src.database` imports.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable, MutableMapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, cast

import pandas as pd
import streamlit as st

from src.auth import AuthContext, AuthorizationError, require_explicit_manager
from src.history_store import run_async
from src.models import get_hub_today
from src.performance_models import CsvFileKind, DateWindow
from src.performance_service import SessionFactory
from src.samsara_csv import (
    RawCsvUpload,
    compute_batch_source_digest,
    compute_file_sha256,
    sanitize_upload_filename,
)
from src.samsara_preview import ImportProposal, resolve_import_proposal

logger = logging.getLogger(__name__)

SAMSARA_EXPORT_PROMPT_PATH: Path = (
    Path(__file__).resolve().parents[2] / "docs" / "SAMSARA_AI_EXPORT_PROMPT.md"
)

SAMSARA_UPLOAD_SIGNATURE_KEY: str = "samsara_upload_signature"

SAMSARA_DERIVED_STATE_KEYS: tuple[str, ...] = (
    "samsara_identity_decisions",
    "samsara_shift_decisions",
    "samsara_yellow_ack",
    "samsara_preview_fingerprint",
    "samsara_preview_result",
    "samsara_commit_status",
    "samsara_commit_error",
    "samsara_last_error",
)

SAMSARA_DERIVED_STATE_PREFIXES: tuple[str, ...] = (
    "samsara_id_action_",
    "samsara_id_target_",
    "samsara_id_archive_",
    "samsara_shift_decision_",
)

CSV_FILE_KIND_LABELS: dict[CsvFileKind | None, str] = {
    CsvFileKind.DRIVER_SUMMARY: "CSV 1 · Driver Summary",
    CsvFileKind.SHIFT_RECORDS: "CSV 2 · Shift Detail",
    CsvFileKind.HUB_SUMMARY: "CSV 3 · Hub Summary",
    None: "Unrecognized",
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
class SamsaraUploadViewResult:
    """Read-only result returned by `render_samsara_import_view` for Row 32a."""

    upload_signature: str
    stale_state_cleared: bool
    selected_window: DateWindow | None
    covered_window: DateWindow | None
    source_digest: str
    detected_files: tuple[DetectedUploadFileSummary, ...]
    file_kinds_present: tuple[CsvFileKind, ...]
    proposal: ImportProposal | None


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
            session_factory=session_factory,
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


def render_samsara_import_view(
    *,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    as_of_date: date | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> SamsaraUploadViewResult | None:
    """Renders the Manager-only Samsara CSV upload & file-detection view (Row 32a)."""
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
        return SamsaraUploadViewResult(
            upload_signature=signature,
            stale_state_cleared=stale_cleared,
            selected_window=selected_window,
            covered_window=None,
            source_digest="",
            detected_files=(),
            file_kinds_present=(),
            proposal=None,
        )

    try:
        proposal = load_samsara_import_proposal(
            uploads,
            auth_context=ctx,
            selected_window=selected_window,
            session_factory=session_factory,
            async_runner=async_runner,
        )
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to analyze Samsara CSV uploads."
        )
        return None
    except Exception:
        logger.exception("Failed to resolve Samsara CSV import proposal.")
        st.warning(
            "Unable to analyze uploaded Samsara CSV files right now. "
            "Please try again shortly."
        )
        return None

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

    return SamsaraUploadViewResult(
        upload_signature=signature,
        stale_state_cleared=stale_cleared,
        selected_window=selected_window,
        covered_window=proposal.covered_window,
        source_digest=source_digest,
        detected_files=detected_files,
        file_kinds_present=proposal.file_kinds_present,
        proposal=proposal,
    )


__all__ = [
    "CSV_FILE_KIND_LABELS",
    "SAMSARA_DERIVED_STATE_KEYS",
    "SAMSARA_DERIVED_STATE_PREFIXES",
    "SAMSARA_EXPORT_PROMPT_PATH",
    "SAMSARA_UPLOAD_SIGNATURE_KEY",
    "DetectedUploadFileSummary",
    "SamsaraUploadViewResult",
    "build_detected_upload_summaries",
    "build_uploaded_files_summary_df",
    "clear_stale_samsara_derived_state",
    "compute_upload_input_signature",
    "extract_raw_csv_uploads",
    "format_csv_file_kind",
    "load_samsara_export_prompt_text",
    "load_samsara_import_proposal",
    "render_samsara_import_view",
    "run_async",
    "sync_upload_signature_and_clear_stale_state",
]
