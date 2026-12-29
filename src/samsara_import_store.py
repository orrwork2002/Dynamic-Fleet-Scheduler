"""Read-only Samsara import reference loader & session-bound write primitives (`D-014h`, Tasks 25–26).

Loads all persisted reference state needed to resolve a Samsara CSV import proposal in
ONE bounded, read-only SQLAlchemy 2.0 async session (zero writes, `seed_defaults=False`):
- Active and inactive `DriverProfileORM` roster rows (never auto-promoting inactive or
  archived drivers into the active scheduling roster).
- Saved `SamsaraDriverMappingORM` rows (`SavedDriverMappingRef`).
- Archived `PerformanceArchivedDriverORM` rows (`ArchivedDriverRef`).
- Existing `SamsaraShiftRecordORM` rows (`SamsaraShiftRecordDTO`) with exact row-version
  lookups by `shift_record_id`, `natural_shift_key`, and `samsara_shift_id`.
- Committed `SamsaraImportBatchORM` content digests and per-file SHA-256 hashes
  (strictly content-based, never filename-based).

Zero `streamlit` imports, zero `run_async()` calls, and zero imports from
`src.ranking_store`, `src.performance_service`, or `src.ui`.
Every public entry point enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any, TypeVar

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.attendance_time import coerce_db_utc_datetime
from src.auth import AuthContext, format_manager_actor, require_explicit_manager
from src.database import (
    DriverProfileORM,
    PerformanceArchivedDriverORM,
    PerformanceExceptionORM,
    SamsaraDriverMappingORM,
    SamsaraDriverSummaryORM,
    SamsaraHubSummaryORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SamsaraShiftRevisionORM,
    get_db_session,
    init_db,
)
from src.models import DRIVER_NAME_ALIASES, normalize_driver_name
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    IdentityCandidate,
    IdentityDecision,
    IdentityResolutionAction,
    SamsaraDriverSummaryDTO,
    SamsaraHubSummaryDTO,
    SamsaraShiftRecordDTO,
    ShiftDiffOperation,
    ShiftDiffRecord,
    SummaryValidationResult,
)
from src.performance_store import _shift_orm_to_dto
from src.samsara_csv import (
    ArchivedDriverRef,
    IdentityReferenceData,
    SavedDriverMappingRef,
    compute_natural_shift_key,
    sanitize_upload_filename,
)

_T = TypeVar("_T")
SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]

_CTRL_WS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_COLLAPSE_WS_RE = re.compile(r"\s+")

MAX_SOURCE_KEY_LEN: int = 160
MAX_SOURCE_LABEL_LEN: int = 128
MAX_SAMSARA_ID_LEN: int = 128
MAX_SCHEDULER_NAME_LEN: int = 64
MAX_ARCHIVED_LABEL_LEN: int = 128
MAX_DIGEST_LEN: int = 128
MAX_NATURAL_SHIFT_KEY_LEN: int = 256
MAX_SAMSARA_SHIFT_ID_LEN: int = 128
MAX_DRIVER_STATUS_LEN: int = 32
MAX_HUB_METRIC_LEN: int = 128
MAX_HUB_VALUE_TEXT_LEN: int = 128
MAX_HUB_UNIT_LEN: int = 32


class ImportBatchStatus(StrEnum):
    """Canonical lifecycle states matching `ck_samsara_import_batches_status`."""

    PREVIEW = "preview"
    COMMITTED = "committed"
    ROLLED_BACK = "rolled_back"


__all__ = [
    "AppliedShiftReversalsResult",
    "CommittedBatchDigestRef",
    "FinalizedImportBatchResult",
    "IdentityWriteOperation",
    "IdentityWritePlan",
    "ImportBatchStatus",
    "ImportReferenceState",
    "RolledBackImportBatchResult",
    "SessionFactory",
    "StagedIdentityWritesResult",
    "StagedShiftRevisionsWriteResult",
    "StagedSummariesWriteResult",
    "apply_batch_shift_reversals_in_session",
    "apply_shift_record_snapshot_to_row",
    "finalize_import_batch_in_session",
    "find_active_committed_batch_by_digest_in_session",
    "load_import_reference_state",
    "load_import_reference_state_in_session",
    "mark_import_batch_rolled_back_in_session",
    "normalize_archived_driver_label",
    "plan_identity_decision_writes_in_session",
    "serialize_shift_record_snapshot",
    "stage_identity_write_plan_in_session",
    "stage_import_batch_row_in_session",
    "stage_import_summaries_in_session",
    "stage_shift_records_and_revisions_in_session",
]


@dataclass(frozen=True)
class CommittedBatchDigestRef:
    """Immutable content-digest metadata for a previously committed Samsara import batch."""

    batch_id: int
    window: DateWindow
    content_set_digest: str
    file_sha256_hashes: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({})
    )
    file_sha256_set: frozenset[str] = frozenset()
    source_basenames: tuple[str, ...] = ()
    committed_at_utc: datetime | None = None
    actor: str = ""
    version: int = 1


@dataclass(frozen=True)
class ImportReferenceState:
    """Single-session read-only reference snapshot for Samsara import proposals."""

    active_scheduler_names: tuple[str, ...] = ()
    inactive_scheduler_names: tuple[str, ...] = ()
    roster_shift_types: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({})
    )
    saved_mappings: tuple[SavedDriverMappingRef, ...] = ()
    archived_drivers: tuple[ArchivedDriverRef, ...] = ()
    existing_shifts: tuple[SamsaraShiftRecordDTO, ...] = ()
    shift_versions_by_id: Mapping[int, int] = field(
        default_factory=lambda: MappingProxyType({})
    )
    shift_versions_by_natural_key: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType({})
    )
    shift_versions_by_samsara_id: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType({})
    )
    committed_batches: tuple[CommittedBatchDigestRef, ...] = ()
    committed_content_digests: frozenset[str] = frozenset()
    committed_file_sha256_hashes: frozenset[str] = frozenset()

    def to_identity_reference_data(
        self,
        *,
        extra_aliases: Mapping[str, str] | None = None,
    ) -> IdentityReferenceData:
        """Builds pure `IdentityReferenceData` using active roster names and canonical aliases.

        Inactive and archived drivers are NEVER included in `active_scheduler_names`.
        """
        merged_aliases: dict[str, str] = dict(DRIVER_NAME_ALIASES)
        if extra_aliases:
            for alias_key, target_name in extra_aliases.items():
                clean_k = str(alias_key).strip()
                clean_v = str(target_name).strip()
                if clean_k and clean_v:
                    merged_aliases[clean_k] = clean_v
        return IdentityReferenceData(
            active_scheduler_names=self.active_scheduler_names,
            saved_mappings=self.saved_mappings,
            archived_drivers=self.archived_drivers,
            extra_aliases=MappingProxyType(merged_aliases),
        )

    def find_matching_committed_batches(
        self,
        *,
        content_set_digest: str,
        window: DateWindow | None = None,
    ) -> tuple[CommittedBatchDigestRef, ...]:
        """Returns committed batches matching `content_set_digest` (and optional `window`)."""
        target_digest = str(content_set_digest or "").strip().lower()
        if not target_digest:
            return ()
        return tuple(
            batch
            for batch in self.committed_batches
            if batch.content_set_digest == target_digest
            and (window is None or batch.window == window)
        )

    def find_committed_batches_by_file_sha256(
        self,
        file_sha256: str,
    ) -> tuple[CommittedBatchDigestRef, ...]:
        """Returns committed batches containing an individual file with `file_sha256`."""
        target_sha = str(file_sha256 or "").strip().lower()
        if not target_sha:
            return ()
        return tuple(
            batch
            for batch in self.committed_batches
            if target_sha in batch.file_sha256_set
        )

    def get_shift_version(
        self,
        *,
        shift_record_id: int | None = None,
        natural_shift_key: str | None = None,
        samsara_shift_id: str | None = None,
    ) -> int | None:
        """Looks up the persisted optimistic-lock version of an existing shift record."""
        if shift_record_id is not None:
            ver = self.shift_versions_by_id.get(int(shift_record_id))
            if ver is not None:
                return ver
        if natural_shift_key is not None:
            clean_key = natural_shift_key.strip()
            if clean_key:
                ver = self.shift_versions_by_natural_key.get(clean_key)
                if ver is not None:
                    return ver
        if samsara_shift_id is not None:
            clean_sid = samsara_shift_id.strip()
            if clean_sid:
                ver = self.shift_versions_by_samsara_id.get(clean_sid)
                if ver is not None:
                    return ver
        return None


async def run_import_read_session(
    fn: Callable[[AsyncSession], Awaitable[_T]],
    *,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> _T:
    """Executes an async read-only callback using an existing session, factory, or DB session."""
    if session is not None:
        return await fn(session)
    if session_factory is not None:
        async with session_factory() as db:
            return await fn(db)
    await init_db()
    async with get_db_session() as db:
        return await fn(db)


async def load_import_reference_state_in_session(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None,
) -> ImportReferenceState:
    """Loads all Samsara import reference data in one read-only session (zero writes).

    Enforces `require_explicit_manager(auth_context)` BEFORE executing any SQL.
    """
    require_explicit_manager(auth_context)

    # 1. Active & inactive roster rows (scalar projection avoids junction selectinloads).
    roster_rows = (
        await session.execute(
            select(
                DriverProfileORM.name,
                DriverProfileORM.shift_type,
                DriverProfileORM.status,
            ).order_by(
                DriverProfileORM.roster_order.asc(),
                DriverProfileORM.name.asc(),
            )
        )
    ).all()

    active_names: list[str] = []
    inactive_names: list[str] = []
    roster_shift_types: dict[str, str] = {}
    scheduler_display_names: dict[str, str] = {}
    for raw_name, raw_shift, raw_status in roster_rows:
        clean_name = str(raw_name or "").strip()
        if not clean_name:
            continue
        scheduler_display_names[clean_name.lower()] = clean_name
        if str(raw_status or "").strip().lower() == "active":
            active_names.append(clean_name)
            roster_shift_types[clean_name] = str(raw_shift or "").strip()
        else:
            inactive_names.append(clean_name)

    # 2. Archived performance-only drivers (strictly separate from active roster).
    archived_orm_rows = (
        (
            await session.execute(
                select(PerformanceArchivedDriverORM).order_by(
                    PerformanceArchivedDriverORM.id.asc()
                )
            )
        )
        .scalars()
        .all()
    )
    archived_refs: list[ArchivedDriverRef] = []
    archived_labels: dict[int, tuple[str, str | None]] = {}
    for arch in archived_orm_rows:
        arch_id = int(arch.id)
        ext_id = (
            str(arch.samsara_driver_id).strip()
            if arch.samsara_driver_id is not None
            and str(arch.samsara_driver_id).strip()
            else None
        )
        archived_refs.append(
            ArchivedDriverRef(
                archived_driver_id=arch_id,
                display_label=str(arch.display_label).strip(),
                external_samsara_id=ext_id,
            )
        )
        archived_labels[arch_id] = (str(arch.display_label).strip(), ext_id)

    # 3. Saved Samsara driver mappings.
    mapping_orm_rows = (
        (
            await session.execute(
                select(SamsaraDriverMappingORM).order_by(
                    SamsaraDriverMappingORM.id.asc()
                )
            )
        )
        .scalars()
        .all()
    )
    saved_mappings: list[SavedDriverMappingRef] = []
    for m_row in mapping_orm_rows:
        m_ext_id = (
            str(m_row.samsara_driver_id).strip()
            if m_row.samsara_driver_id is not None
            and str(m_row.samsara_driver_id).strip()
            else None
        )
        if m_row.scheduler_driver_name is not None:
            raw_sched = str(m_row.scheduler_driver_name).strip()
            display_sched = scheduler_display_names.get(raw_sched.lower(), raw_sched)
            target_identity = CanonicalDriverIdentity.for_scheduler(
                display_sched,
                external_samsara_id=m_ext_id,
            )
        else:
            assert m_row.archived_driver_id is not None
            arch_id = int(m_row.archived_driver_id)
            arch_label, arch_ext = archived_labels.get(
                arch_id, (f"Archived Driver #{arch_id}", None)
            )
            target_identity = CanonicalDriverIdentity.for_archived(
                arch_id,
                arch_label,
                external_samsara_id=m_ext_id or arch_ext,
            )
        saved_mappings.append(
            SavedDriverMappingRef(
                source_identity_key=str(m_row.source_key).strip(),
                source_driver_name=str(m_row.source_label).strip(),
                target_identity=target_identity,
                external_samsara_id=m_ext_id,
            )
        )

    # 4. Existing persisted Samsara shift records + exact version maps.
    shift_orm_rows = (
        (
            await session.execute(
                select(SamsaraShiftRecordORM).order_by(
                    SamsaraShiftRecordORM.shift_date.asc(),
                    SamsaraShiftRecordORM.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    existing_shifts: list[SamsaraShiftRecordDTO] = []
    versions_by_id: dict[int, int] = {}
    versions_by_nat_key: dict[str, int] = {}
    versions_by_sid: dict[str, int] = {}
    for s_row in shift_orm_rows:
        dto = _shift_orm_to_dto(
            s_row,
            archived_labels=archived_labels,
            scheduler_display_names=scheduler_display_names,
        )
        existing_shifts.append(dto)
        if dto.shift_record_id is not None:
            versions_by_id[dto.shift_record_id] = dto.version
        versions_by_nat_key[dto.natural_shift_key] = dto.version
        if dto.samsara_shift_id is not None:
            versions_by_sid[dto.samsara_shift_id] = dto.version

    # 5. Active committed import batches (excludes preview & rolled_back batches).
    batch_orm_rows = (
        (
            await session.execute(
                select(SamsaraImportBatchORM)
                .where(SamsaraImportBatchORM.status == "committed")
                .order_by(
                    SamsaraImportBatchORM.committed_at.desc(),
                    SamsaraImportBatchORM.id.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    committed_batches: list[CommittedBatchDigestRef] = []
    all_content_digests: set[str] = set()
    all_file_hashes: set[str] = set()
    for b_row in batch_orm_rows:
        raw_hashes = (
            b_row.file_sha256_hashes_json
            if isinstance(b_row.file_sha256_hashes_json, Mapping)
            else {}
        )
        norm_hashes: dict[str, str] = {}
        for fname, digest_val in raw_hashes.items():
            clean_fname = str(fname or "").strip()
            clean_sha = str(digest_val or "").strip().lower()
            if clean_fname and clean_sha:
                norm_hashes[clean_fname] = clean_sha
        sha_set = frozenset(norm_hashes.values())
        content_digest = str(b_row.content_set_digest or "").strip().lower()
        if content_digest:
            all_content_digests.add(content_digest)
        all_file_hashes.update(sha_set)

        basenames = tuple(
            str(item).strip()
            for item in (b_row.source_basenames_json or ())
            if str(item).strip()
        )
        committed_batches.append(
            CommittedBatchDigestRef(
                batch_id=int(b_row.id),
                window=DateWindow(
                    start_date=b_row.window_start_date,
                    end_date=b_row.window_end_date,
                ),
                content_set_digest=content_digest,
                file_sha256_hashes=MappingProxyType(norm_hashes),
                file_sha256_set=sha_set,
                source_basenames=basenames,
                committed_at_utc=coerce_db_utc_datetime(b_row.committed_at),
                actor=str(b_row.actor or "").strip(),
                version=int(b_row.version),
            )
        )

    return ImportReferenceState(
        active_scheduler_names=tuple(active_names),
        inactive_scheduler_names=tuple(inactive_names),
        roster_shift_types=MappingProxyType(roster_shift_types),
        saved_mappings=tuple(saved_mappings),
        archived_drivers=tuple(archived_refs),
        existing_shifts=tuple(existing_shifts),
        shift_versions_by_id=MappingProxyType(versions_by_id),
        shift_versions_by_natural_key=MappingProxyType(versions_by_nat_key),
        shift_versions_by_samsara_id=MappingProxyType(versions_by_sid),
        committed_batches=tuple(committed_batches),
        committed_content_digests=frozenset(all_content_digests),
        committed_file_sha256_hashes=frozenset(all_file_hashes),
    )


async def load_import_reference_state(
    *,
    auth_context: AuthContext | None,
    session: AsyncSession | None = None,
    session_factory: SessionFactory | None = None,
) -> ImportReferenceState:
    """Standalone read-only wrapper around `load_import_reference_state_in_session`.

    Enforces `require_explicit_manager(auth_context)` BEFORE opening any DB session.
    """
    ctx = require_explicit_manager(auth_context)

    async def _op(db: AsyncSession) -> ImportReferenceState:
        return await load_import_reference_state_in_session(db, auth_context=ctx)

    return await run_import_read_session(
        _op,
        session=session,
        session_factory=session_factory,
    )


# ==============================================================================
# ROW 26b — SESSION-BOUND BATCH & IDENTITY STAGING PRIMITIVES (FLUSH ONLY)
# ==============================================================================


def _clean_bounded_text(
    value: str,
    field_name: str,
    *,
    max_len: int,
) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a str, got {type(value).__name__}.")
    cleaned = _COLLAPSE_WS_RE.sub(" ", _CTRL_WS_RE.sub(" ", value)).strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be non-empty.")
    if len(cleaned) > max_len:
        raise ValueError(
            f"{field_name} exceeds maximum length {max_len} (got {len(cleaned)})."
        )
    return cleaned


def _clean_optional_bounded_text(
    value: str | None,
    field_name: str,
    *,
    max_len: int,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(
            f"{field_name} must be a str or None, got {type(value).__name__}."
        )
    cleaned = _COLLAPSE_WS_RE.sub(" ", _CTRL_WS_RE.sub(" ", value)).strip()
    if not cleaned:
        return None
    if len(cleaned) > max_len:
        raise ValueError(
            f"{field_name} exceeds maximum length {max_len} (got {len(cleaned)})."
        )
    return cleaned


def normalize_archived_driver_label(label: str) -> str:
    """Normalizes an archived driver display label for `performance_archived_drivers`."""
    return _clean_bounded_text(
        label, "display_label", max_len=MAX_ARCHIVED_LABEL_LEN
    ).lower()


async def find_active_committed_batch_by_digest_in_session(
    session: AsyncSession,
    *,
    content_set_digest: str,
    window: DateWindow,
    auth_context: AuthContext | None,
) -> int | None:
    """Returns the ID of an active committed batch matching `(content_set_digest, window)`."""
    require_explicit_manager(auth_context)
    if not isinstance(window, DateWindow):
        raise TypeError(f"window must be DateWindow, got {type(window).__name__}.")
    clean_digest = _clean_bounded_text(
        content_set_digest, "content_set_digest", max_len=MAX_DIGEST_LEN
    ).lower()
    row_id = await session.scalar(
        select(SamsaraImportBatchORM.id)
        .where(
            SamsaraImportBatchORM.status == ImportBatchStatus.COMMITTED.value,
            SamsaraImportBatchORM.content_set_digest == clean_digest,
            SamsaraImportBatchORM.window_start_date == window.start_date,
            SamsaraImportBatchORM.window_end_date == window.end_date,
        )
        .order_by(SamsaraImportBatchORM.id.asc())
        .limit(1)
    )
    return int(row_id) if row_id is not None else None


@dataclass(frozen=True)
class IdentityWriteOperation:
    """Validated session-scoped persistence plan for one `IdentityDecision`."""

    source_key: str
    source_label: str
    action: IdentityResolutionAction
    external_samsara_id: str | None = None
    canonical_active_scheduler_name: str | None = None
    archived_display_label: str | None = None
    archived_normalized_label: str | None = None
    reused_archived_driver_id: int | None = None
    needs_create_archived: bool = False
    existing_mapping_id: int | None = None
    needs_mapping_write: bool = False


@dataclass(frozen=True)
class IdentityWritePlan:
    """Read-only validated plan of archived-driver and mapping writes for a batch."""

    operations: tuple[IdentityWriteOperation, ...] = ()
    skipped_source_keys: frozenset[str] = frozenset()

    @property
    def has_effective_writes(self) -> bool:
        return any(
            op.needs_create_archived or op.needs_mapping_write for op in self.operations
        )


@dataclass(frozen=True)
class StagedIdentityWritesResult:
    """Flushed (uncommitted) identity write outputs with real DB IDs for `26c`."""

    resolved_by_source_key: Mapping[str, CanonicalDriverIdentity] = field(
        default_factory=lambda: MappingProxyType({})
    )
    created_archived_driver_ids: tuple[int, ...] = ()
    reused_archived_driver_ids: tuple[int, ...] = ()
    upserted_mapping_ids: tuple[int, ...] = ()


async def plan_identity_decision_writes_in_session(
    session: AsyncSession,
    *,
    decisions: Sequence[IdentityDecision],
    candidates_by_source_key: Mapping[str, IdentityCandidate] | None = None,
    auth_context: AuthContext | None,
) -> IdentityWritePlan:
    """Validates `IdentityDecision`s against live DB rows read-only BEFORE any write.

    - Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
    - Verifies `MAP` targets exist as **Active** `DriverProfileORM` rows (fail-closed if
      inactive, missing, or ambiguous; NEVER auto-enrolls into `driver_profiles`).
    - Verifies explicit `archived_driver_id` targets exist in `performance_archived_drivers`.
    - Identifies reused vs new archived drivers and new/changed vs unchanged mappings.
    """
    require_explicit_manager(auth_context)
    if not decisions:
        return IdentityWritePlan()

    candidates = candidates_by_source_key or {}
    deduped: dict[str, IdentityDecision] = {}
    for dec in decisions:
        if not isinstance(dec, IdentityDecision):
            raise TypeError(f"Expected IdentityDecision, got {type(dec).__name__}.")
        prior = deduped.get(dec.source_identity_key)
        if prior is not None and prior != dec:
            raise ValueError(
                f"Conflicting IdentityDecision entries for source_identity_key="
                f"{dec.source_identity_key!r}."
            )
        deduped[dec.source_identity_key] = dec

    # 1. Load live Active roster names (read-only) to validate MAP targets fail-closed.
    roster_rows = (
        await session.execute(
            select(DriverProfileORM.name, DriverProfileORM.status).order_by(
                DriverProfileORM.name.asc()
            )
        )
    ).all()
    active_by_lower: dict[str, list[str]] = {}
    active_by_norm: dict[str, list[str]] = {}
    for raw_name, raw_status in roster_rows:
        if str(raw_status or "").strip().lower() != "active":
            continue
        clean_name = str(raw_name or "").strip()
        if not clean_name:
            continue
        active_by_lower.setdefault(clean_name.lower(), []).append(clean_name)
        norm_key = normalize_driver_name(clean_name).strip().lower()
        active_by_norm.setdefault(norm_key, []).append(clean_name)

    # 2. Load existing archived drivers (read-only) to match by ID, external ID, or label.
    archived_rows = (
        (
            await session.execute(
                select(PerformanceArchivedDriverORM).order_by(
                    PerformanceArchivedDriverORM.id.asc()
                )
            )
        )
        .scalars()
        .all()
    )
    archived_by_id: dict[int, PerformanceArchivedDriverORM] = {
        int(row.id): row for row in archived_rows
    }
    archived_by_ext_id: dict[str, PerformanceArchivedDriverORM] = {
        str(row.samsara_driver_id).strip(): row
        for row in archived_rows
        if row.samsara_driver_id is not None and str(row.samsara_driver_id).strip()
    }
    archived_by_norm_label: dict[str, list[PerformanceArchivedDriverORM]] = {}
    for row in archived_rows:
        archived_by_norm_label.setdefault(
            str(row.normalized_label).strip().lower(), []
        ).append(row)

    # 3. Load existing saved mappings for the decision source keys (read-only).
    non_skip_keys = [
        skey
        for skey, dec in deduped.items()
        if dec.action is not IdentityResolutionAction.SKIP
    ]
    existing_mappings_by_key: dict[str, SamsaraDriverMappingORM] = {}
    if non_skip_keys:
        map_rows = (
            (
                await session.execute(
                    select(SamsaraDriverMappingORM).where(
                        SamsaraDriverMappingORM.source_key.in_(non_skip_keys)
                    )
                )
            )
            .scalars()
            .all()
        )
        for m_row in map_rows:
            existing_mappings_by_key[str(m_row.source_key).strip()] = m_row

    operations: list[IdentityWriteOperation] = []
    skipped_keys: set[str] = set()

    for skey in sorted(deduped.keys()):
        dec = deduped[skey]
        if dec.action is IdentityResolutionAction.SKIP:
            skipped_keys.add(skey)
            continue

        clean_skey = _clean_bounded_text(
            dec.source_identity_key, "source_identity_key", max_len=MAX_SOURCE_KEY_LEN
        )
        cand = candidates.get(clean_skey)
        raw_ext_id = (
            dec.external_samsara_id
            or (cand.external_samsara_id if cand is not None else None)
            or (clean_skey[3:].strip() if clean_skey.startswith("id:") else None)
        )
        clean_ext_id = _clean_optional_bounded_text(
            raw_ext_id, "external_samsara_id", max_len=MAX_SAMSARA_ID_LEN
        )
        raw_label = (
            (cand.source_driver_name if cand is not None else None)
            or dec.archived_display_label
            or dec.target_scheduler_driver_name
            or clean_skey
        )
        clean_source_label = _clean_bounded_text(
            raw_label, "source_label", max_len=MAX_SOURCE_LABEL_LEN
        )
        existing_map = existing_mappings_by_key.get(clean_skey)

        if dec.action is IdentityResolutionAction.MAP:
            assert dec.target_scheduler_driver_name is not None
            raw_target = _clean_bounded_text(
                dec.target_scheduler_driver_name,
                "target_scheduler_driver_name",
                max_len=MAX_SCHEDULER_NAME_LEN,
            )
            exact_matches = active_by_lower.get(raw_target.lower(), [])
            if len(exact_matches) == 1:
                canonical_active_name = exact_matches[0]
            elif len(exact_matches) > 1:
                raise ValueError(
                    f"Ambiguous Active scheduler driver target {raw_target!r}."
                )
            else:
                norm_target = normalize_driver_name(raw_target).strip().lower()
                alias_matches = active_by_norm.get(norm_target, [])
                if len(alias_matches) == 1:
                    canonical_active_name = alias_matches[0]
                elif len(alias_matches) > 1:
                    raise ValueError(
                        f"Ambiguous Active scheduler driver target {raw_target!r}."
                    )
                else:
                    raise ValueError(
                        f"Target scheduler driver {raw_target!r} is not an Active "
                        "driver in driver_profiles; refusing to map or enroll."
                    )

            canonical_active_name = _clean_bounded_text(
                canonical_active_name,
                "scheduler_driver_name",
                max_len=MAX_SCHEDULER_NAME_LEN,
            )
            unchanged_map = (
                existing_map is not None
                and existing_map.scheduler_driver_name == canonical_active_name
                and existing_map.archived_driver_id is None
                and existing_map.source_label == clean_source_label
                and existing_map.samsara_driver_id == clean_ext_id
            )
            operations.append(
                IdentityWriteOperation(
                    source_key=clean_skey,
                    source_label=clean_source_label,
                    action=IdentityResolutionAction.MAP,
                    external_samsara_id=clean_ext_id,
                    canonical_active_scheduler_name=canonical_active_name,
                    existing_mapping_id=(
                        int(existing_map.id) if existing_map is not None else None
                    ),
                    needs_mapping_write=not unchanged_map,
                )
            )
            continue

        # IdentityResolutionAction.ARCHIVE
        reused_row: PerformanceArchivedDriverORM | None = None
        if dec.archived_driver_id is not None:
            reused_row = archived_by_id.get(dec.archived_driver_id)
            if reused_row is None:
                raise ValueError(
                    f"Archived driver id={dec.archived_driver_id} does not exist."
                )
            display_label = _clean_bounded_text(
                reused_row.display_label,
                "display_label",
                max_len=MAX_ARCHIVED_LABEL_LEN,
            )
            norm_label = normalize_archived_driver_label(display_label)
        else:
            raw_arch_label = (
                dec.archived_display_label
                or (cand.source_driver_name if cand is not None else None)
                or clean_source_label
            )
            display_label = _clean_bounded_text(
                raw_arch_label, "display_label", max_len=MAX_ARCHIVED_LABEL_LEN
            )
            norm_label = normalize_archived_driver_label(display_label)

            if clean_ext_id is not None:
                reused_row = archived_by_ext_id.get(clean_ext_id)
            else:
                idless_matches = [
                    cand_arch
                    for cand_arch in archived_by_norm_label.get(norm_label, [])
                    if cand_arch.samsara_driver_id is None
                ]
                if len(idless_matches) == 1:
                    reused_row = idless_matches[0]

        if reused_row is not None:
            reused_id = int(reused_row.id)
            unchanged_map = (
                existing_map is not None
                and existing_map.scheduler_driver_name is None
                and existing_map.archived_driver_id == reused_id
                and existing_map.source_label == clean_source_label
                and existing_map.samsara_driver_id == clean_ext_id
            )
            operations.append(
                IdentityWriteOperation(
                    source_key=clean_skey,
                    source_label=clean_source_label,
                    action=IdentityResolutionAction.ARCHIVE,
                    external_samsara_id=clean_ext_id,
                    archived_display_label=display_label,
                    archived_normalized_label=norm_label,
                    reused_archived_driver_id=reused_id,
                    needs_create_archived=False,
                    existing_mapping_id=(
                        int(existing_map.id) if existing_map is not None else None
                    ),
                    needs_mapping_write=not unchanged_map,
                )
            )
        else:
            operations.append(
                IdentityWriteOperation(
                    source_key=clean_skey,
                    source_label=clean_source_label,
                    action=IdentityResolutionAction.ARCHIVE,
                    external_samsara_id=clean_ext_id,
                    archived_display_label=display_label,
                    archived_normalized_label=norm_label,
                    reused_archived_driver_id=None,
                    needs_create_archived=True,
                    existing_mapping_id=(
                        int(existing_map.id) if existing_map is not None else None
                    ),
                    needs_mapping_write=True,
                )
            )

    return IdentityWritePlan(
        operations=tuple(operations),
        skipped_source_keys=frozenset(skipped_keys),
    )


async def stage_import_batch_row_in_session(
    session: AsyncSession,
    *,
    window: DateWindow,
    source_basenames: Sequence[str],
    file_sha256_hashes: Mapping[str, str],
    content_set_digest: str,
    reconciliation_payload: Mapping[str, Any],
    inserted_shift_count: int,
    updated_shift_count: int,
    unchanged_shift_count: int,
    skipped_shift_count: int,
    preview_digest: str,
    auth_context: AuthContext | None,
) -> int:
    """Inserts a sanitized `SamsaraImportBatchORM(status='preview')` and flushes (NO commit)."""
    ctx = require_explicit_manager(auth_context)
    if not isinstance(window, DateWindow):
        raise TypeError(f"window must be DateWindow, got {type(window).__name__}.")
    for count_name, count_val in (
        ("inserted_shift_count", inserted_shift_count),
        ("updated_shift_count", updated_shift_count),
        ("unchanged_shift_count", unchanged_shift_count),
        ("skipped_shift_count", skipped_shift_count),
    ):
        if isinstance(count_val, bool) or not isinstance(count_val, int):
            raise TypeError(f"{count_name} must be an int.")
        if count_val < 0:
            raise ValueError(f"{count_name} must be >= 0, got {count_val}.")

    clean_content_digest = _clean_bounded_text(
        content_set_digest, "content_set_digest", max_len=MAX_DIGEST_LEN
    ).lower()
    clean_preview_digest = _clean_bounded_text(
        preview_digest, "preview_digest", max_len=MAX_DIGEST_LEN
    ).lower()

    sanitized_basenames = [
        sanitize_upload_filename(str(name)) for name in source_basenames
    ]
    sanitized_hashes: dict[str, str] = {}
    for raw_name, raw_sha in file_sha256_hashes.items():
        safe_name = sanitize_upload_filename(str(raw_name))
        key_name = safe_name
        suffix = 2
        while key_name in sanitized_hashes:
            key_name = f"{safe_name}#{suffix}"
            suffix += 1
        sanitized_hashes[key_name] = _clean_bounded_text(
            str(raw_sha), "file_sha256", max_len=MAX_DIGEST_LEN
        ).lower()

    actor = format_manager_actor(ctx)
    batch_row = SamsaraImportBatchORM(
        status=ImportBatchStatus.PREVIEW.value,
        window_start_date=window.start_date,
        window_end_date=window.end_date,
        source_basenames_json=sanitized_basenames,
        file_sha256_hashes_json=sanitized_hashes,
        content_set_digest=clean_content_digest,
        reconciliation_json=dict(reconciliation_payload),
        inserted_shift_count=inserted_shift_count,
        updated_shift_count=updated_shift_count,
        unchanged_shift_count=unchanged_shift_count,
        skipped_shift_count=skipped_shift_count,
        preview_digest=clean_preview_digest,
        yellow_acknowledgements_json={},
        actor=actor,
        committed_at=None,
        rolled_back_at=None,
        rolled_back_by=None,
        version=1,
    )
    session.add(batch_row)
    await session.flush()
    return int(batch_row.id)


async def stage_identity_write_plan_in_session(
    session: AsyncSession,
    plan: IdentityWritePlan,
    *,
    auth_context: AuthContext | None,
) -> StagedIdentityWritesResult:
    """Applies validated archived-driver & mapping writes inside `session` (flush only, NO commit).

    NEVER inserts, updates, or promotes any row in `driver_profiles`.
    """
    ctx = require_explicit_manager(auth_context)
    if not isinstance(plan, IdentityWritePlan):
        raise TypeError(f"plan must be IdentityWritePlan, got {type(plan).__name__}.")
    if not plan.operations:
        return StagedIdentityWritesResult()

    actor = format_manager_actor(ctx)
    now_utc = datetime.now(UTC)

    resolved_by_source_key: dict[str, CanonicalDriverIdentity] = {}
    created_archived_ids: list[int] = []
    reused_archived_ids: list[int] = []
    upserted_mapping_ids: list[int] = []

    # Track archived drivers created earlier in this same batch to avoid duplicates.
    created_by_ext_id: dict[str, PerformanceArchivedDriverORM] = {}
    created_by_norm_label: dict[str, PerformanceArchivedDriverORM] = {}

    for op in plan.operations:
        if op.action is IdentityResolutionAction.MAP:
            assert op.canonical_active_scheduler_name is not None
            target_ident = CanonicalDriverIdentity.for_scheduler(
                op.canonical_active_scheduler_name,
                external_samsara_id=op.external_samsara_id,
            )
            resolved_by_source_key[op.source_key] = target_ident

            if op.needs_mapping_write:
                if op.existing_mapping_id is not None:
                    existing_map = await session.get(
                        SamsaraDriverMappingORM, op.existing_mapping_id
                    )
                    if existing_map is None:
                        raise ValueError(
                            f"Expected SamsaraDriverMappingORM id={op.existing_mapping_id} not found."
                        )
                    existing_map.source_label = op.source_label
                    existing_map.samsara_driver_id = op.external_samsara_id
                    existing_map.scheduler_driver_name = (
                        op.canonical_active_scheduler_name
                    )
                    existing_map.archived_driver_id = None
                    existing_map.actor = actor
                    existing_map.updated_at = now_utc
                    existing_map.version = int(existing_map.version) + 1
                    await session.flush()
                    upserted_mapping_ids.append(int(existing_map.id))
                else:
                    new_map = SamsaraDriverMappingORM(
                        source_key=op.source_key,
                        source_label=op.source_label,
                        samsara_driver_id=op.external_samsara_id,
                        scheduler_driver_name=op.canonical_active_scheduler_name,
                        archived_driver_id=None,
                        actor=actor,
                        version=1,
                    )
                    session.add(new_map)
                    await session.flush()
                    upserted_mapping_ids.append(int(new_map.id))
            continue

        # IdentityResolutionAction.ARCHIVE
        assert op.archived_display_label is not None
        assert op.archived_normalized_label is not None

        if op.reused_archived_driver_id is not None:
            arch_row = await session.get(
                PerformanceArchivedDriverORM, op.reused_archived_driver_id
            )
            if arch_row is None:
                raise ValueError(
                    f"Archived driver id={op.reused_archived_driver_id} not found."
                )
            real_arch_id = int(arch_row.id)
            if real_arch_id not in reused_archived_ids:
                reused_archived_ids.append(real_arch_id)
            arch_label = str(arch_row.display_label).strip()
            arch_ext_id = (
                str(arch_row.samsara_driver_id).strip()
                if arch_row.samsara_driver_id is not None
                and str(arch_row.samsara_driver_id).strip()
                else op.external_samsara_id
            )
        else:
            batch_reuse: PerformanceArchivedDriverORM | None = None
            if (
                op.external_samsara_id is not None
                and op.external_samsara_id in created_by_ext_id
            ):
                batch_reuse = created_by_ext_id[op.external_samsara_id]
            elif (
                op.external_samsara_id is None
                and op.archived_normalized_label in created_by_norm_label
            ):
                batch_reuse = created_by_norm_label[op.archived_normalized_label]

            if batch_reuse is not None:
                real_arch_id = int(batch_reuse.id)
                arch_label = str(batch_reuse.display_label).strip()
                arch_ext_id = (
                    str(batch_reuse.samsara_driver_id).strip()
                    if batch_reuse.samsara_driver_id is not None
                    else op.external_samsara_id
                )
            else:
                new_arch = PerformanceArchivedDriverORM(
                    display_label=op.archived_display_label,
                    normalized_label=op.archived_normalized_label,
                    samsara_driver_id=op.external_samsara_id,
                    created_by=actor,
                )
                session.add(new_arch)
                await session.flush()
                real_arch_id = int(new_arch.id)
                created_archived_ids.append(real_arch_id)
                if op.external_samsara_id is not None:
                    created_by_ext_id[op.external_samsara_id] = new_arch
                else:
                    created_by_norm_label.setdefault(
                        op.archived_normalized_label, new_arch
                    )
                arch_label = op.archived_display_label
                arch_ext_id = op.external_samsara_id

        real_arch_ident = CanonicalDriverIdentity.for_archived(
            real_arch_id,
            arch_label,
            external_samsara_id=arch_ext_id,
        )
        resolved_by_source_key[op.source_key] = real_arch_ident

        if op.needs_mapping_write:
            if op.existing_mapping_id is not None:
                existing_map = await session.get(
                    SamsaraDriverMappingORM, op.existing_mapping_id
                )
                if existing_map is None:
                    raise ValueError(
                        f"Expected SamsaraDriverMappingORM id={op.existing_mapping_id} not found."
                    )
                existing_map.source_label = op.source_label
                existing_map.samsara_driver_id = op.external_samsara_id
                existing_map.scheduler_driver_name = None
                existing_map.archived_driver_id = real_arch_id
                existing_map.actor = actor
                existing_map.updated_at = now_utc
                existing_map.version = int(existing_map.version) + 1
                await session.flush()
                upserted_mapping_ids.append(int(existing_map.id))
            else:
                new_map = SamsaraDriverMappingORM(
                    source_key=op.source_key,
                    source_label=op.source_label,
                    samsara_driver_id=op.external_samsara_id,
                    scheduler_driver_name=None,
                    archived_driver_id=real_arch_id,
                    actor=actor,
                    version=1,
                )
                session.add(new_map)
                await session.flush()
                upserted_mapping_ids.append(int(new_map.id))

    return StagedIdentityWritesResult(
        resolved_by_source_key=MappingProxyType(resolved_by_source_key),
        created_archived_driver_ids=tuple(created_archived_ids),
        reused_archived_driver_ids=tuple(reused_archived_ids),
        upserted_mapping_ids=tuple(upserted_mapping_ids),
    )


# ==============================================================================
# ROW 26c — SESSION-BOUND SHIFT, REVISION & SUMMARY STAGING (FLUSH ONLY)
# ==============================================================================


def _require_positive_batch_id(batch_id: int) -> int:
    if isinstance(batch_id, bool) or not isinstance(batch_id, int) or batch_id < 1:
        raise ValueError(f"batch_id must be an int >= 1, got {batch_id!r}.")
    return batch_id


def _assert_no_provisional_token(value: str, field_name: str) -> None:
    if "provisional" in value.lower():
        raise ValueError(
            f"{field_name} contains an unremapped provisional key: {value!r}."
        )


def _canonical_decimal_snapshot_str(value: Decimal | None) -> str | None:
    """Formats a persisted `Numeric` Decimal canonically across SQLite/PG round-trips."""
    if value is None:
        return None
    dec = Decimal(str(value))
    if dec == 0:
        return "0"
    return format(dec.normalize(), "f")


def serialize_shift_record_snapshot(row: SamsaraShiftRecordORM) -> dict[str, Any]:
    """Serializes a `SamsaraShiftRecordORM` into a canonical JSON-safe revision snapshot."""

    def _iso_utc(dt: datetime | None) -> str | None:
        coerced = coerce_db_utc_datetime(dt)
        return coerced.isoformat() if coerced is not None else None

    return {
        "id": int(row.id),
        "canonical_driver_key": str(row.canonical_driver_key),
        "shift_date": row.shift_date.isoformat(),
        "on_duty_start_at": _iso_utc(row.on_duty_start_at),
        "first_drive_departure_at": _iso_utc(row.first_drive_departure_at),
        "last_drive_return_at": _iso_utc(row.last_drive_return_at),
        "off_duty_at": _iso_utc(row.off_duty_at),
        "driving_seconds": int(row.driving_seconds),
        "break_seconds": int(row.break_seconds),
        "speeding_seconds": int(row.speeding_seconds),
        "on_duty_seconds": (
            int(row.on_duty_seconds) if row.on_duty_seconds is not None else None
        ),
        "speed_tracked_seconds": (
            int(row.speed_tracked_seconds)
            if row.speed_tracked_seconds is not None
            else None
        ),
        "displayed_speeding_pct": _canonical_decimal_snapshot_str(
            row.displayed_speeding_pct
        ),
        "duty_record_incomplete": bool(row.duty_record_incomplete),
        "quality_codes_json": [str(c) for c in (row.quality_codes_json or ())],
        "data_notes_sanitized": row.data_notes_sanitized,
        "samsara_shift_id": row.samsara_shift_id,
        "natural_shift_key": str(row.natural_shift_key),
        "source_import_batch_id": int(row.source_import_batch_id),
        "last_updated_batch_id": int(row.last_updated_batch_id),
        "version": int(row.version),
    }


@dataclass(frozen=True)
class StagedShiftRevisionsWriteResult:
    """Flushed (uncommitted) shift record and revision IDs for Row `26c`."""

    inserted_shift_ids: tuple[int, ...] = ()
    updated_shift_ids: tuple[int, ...] = ()
    revision_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class StagedSummariesWriteResult:
    """Flushed (uncommitted) CSV 1 driver & CSV 3 hub summary IDs for Row `26c`."""

    driver_summary_ids: tuple[int, ...] = ()
    hub_summary_ids: tuple[int, ...] = ()


async def stage_shift_records_and_revisions_in_session(
    session: AsyncSession,
    *,
    batch_id: int,
    shift_diffs: Sequence[ShiftDiffRecord],
    provisional_to_real_identity_map: Mapping[str, CanonicalDriverIdentity]
    | None = None,
    auth_context: AuthContext | None,
) -> StagedShiftRevisionsWriteResult:
    """Persists exact INSERT/UPDATE shift diffs and immutable revisions (flush only, NO commit).

    - Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
    - Remaps provisional archived identities to real persisted `archived:<id>` keys and
      recomputes `natural_shift_key` via `compute_natural_shift_key`.
    - Locks UPDATE targets (`with_for_update()`), verifies optimistic `version`, preserves
      `id`, `natural_shift_key`, and original `source_import_batch_id` (keeping linked
      `PerformanceExceptionORM` rows intact), and captures full `before_json` & `after_json`.
    - Leaves UNCHANGED and absent pre-existing overlap rows completely untouched.
    """
    require_explicit_manager(auth_context)
    valid_batch_id = _require_positive_batch_id(batch_id)
    prov_map = provisional_to_real_identity_map or {}
    now_utc = datetime.now(UTC)

    inserted_rows: list[SamsaraShiftRecordORM] = []
    updated_records: list[tuple[SamsaraShiftRecordORM, dict[str, Any]]] = []

    for diff in shift_diffs:
        if not isinstance(diff, ShiftDiffRecord):
            raise TypeError(f"Expected ShiftDiffRecord, got {type(diff).__name__}.")
        if diff.operation is ShiftDiffOperation.INSERT:
            if diff.after is None:
                raise ValueError("INSERT shift diff requires after payload.")
            s_in = diff.after
            real_ident = prov_map.get(
                s_in.driver_identity.canonical_key, s_in.driver_identity
            )
            _assert_no_provisional_token(
                real_ident.canonical_key, "canonical_driver_key"
            )
            real_natural_key = compute_natural_shift_key(
                driver_identity=real_ident,
                shift_date=s_in.shift_date,
                on_duty_start_utc=s_in.on_duty_start_utc,
                first_drive_departure_utc=s_in.first_drive_departure_utc,
                last_drive_return_utc=s_in.last_drive_return_utc,
                off_duty_utc=s_in.off_duty_utc,
                samsara_shift_id=s_in.samsara_shift_id,
            )
            _assert_no_provisional_token(real_natural_key, "natural_shift_key")
            clean_nat_key = _clean_bounded_text(
                real_natural_key,
                "natural_shift_key",
                max_len=MAX_NATURAL_SHIFT_KEY_LEN,
            )
            clean_sid = _clean_optional_bounded_text(
                s_in.samsara_shift_id,
                "samsara_shift_id",
                max_len=MAX_SAMSARA_SHIFT_ID_LEN,
            )
            shift_orm = SamsaraShiftRecordORM(
                canonical_driver_key=real_ident.canonical_key,
                shift_date=s_in.shift_date,
                on_duty_start_at=s_in.on_duty_start_utc,
                first_drive_departure_at=s_in.first_drive_departure_utc,
                last_drive_return_at=s_in.last_drive_return_utc,
                off_duty_at=s_in.off_duty_utc,
                driving_seconds=s_in.driving_seconds,
                break_seconds=s_in.break_seconds,
                speeding_seconds=s_in.speeding_seconds,
                on_duty_seconds=s_in.on_duty_seconds,
                speed_tracked_seconds=s_in.speed_tracked_seconds,
                displayed_speeding_pct=s_in.displayed_speeding_pct,
                duty_record_incomplete=s_in.duty_record_incomplete,
                quality_codes_json=[c.value for c in s_in.quality_codes],
                data_notes_sanitized=s_in.data_notes_sanitized,
                samsara_shift_id=clean_sid,
                natural_shift_key=clean_nat_key,
                source_import_batch_id=valid_batch_id,
                last_updated_batch_id=valid_batch_id,
                version=1,
            )
            session.add(shift_orm)
            inserted_rows.append(shift_orm)
            continue

        if diff.operation is ShiftDiffOperation.UPDATE:
            if diff.before is None or diff.after is None:
                raise ValueError(
                    "UPDATE shift diff requires both before and after payloads."
                )
            prior = diff.before
            s_in = diff.after
            if prior.shift_record_id is not None:
                target_stmt = (
                    select(SamsaraShiftRecordORM)
                    .where(SamsaraShiftRecordORM.id == prior.shift_record_id)
                    .with_for_update()
                )
            else:
                target_stmt = (
                    select(SamsaraShiftRecordORM)
                    .where(
                        SamsaraShiftRecordORM.natural_shift_key
                        == prior.natural_shift_key
                    )
                    .with_for_update()
                )
            target_row = (await session.execute(target_stmt)).scalars().first()
            if target_row is None:
                raise ValueError(
                    "Target SamsaraShiftRecordORM no longer exists for update "
                    f"(key={prior.natural_shift_key!r})."
                )
            if int(target_row.version) != int(prior.version):
                raise ValueError(
                    f"Optimistic lock version mismatch on shift id={target_row.id}: "
                    f"expected version={prior.version}, found version={target_row.version}."
                )

            before_snapshot = serialize_shift_record_snapshot(target_row)
            real_ident = prov_map.get(
                s_in.driver_identity.canonical_key, s_in.driver_identity
            )
            _assert_no_provisional_token(
                real_ident.canonical_key, "canonical_driver_key"
            )
            clean_sid = _clean_optional_bounded_text(
                s_in.samsara_shift_id,
                "samsara_shift_id",
                max_len=MAX_SAMSARA_SHIFT_ID_LEN,
            )

            # Update in-place while strictly preserving `id`, `natural_shift_key`,
            # and original `source_import_batch_id`.
            target_row.canonical_driver_key = real_ident.canonical_key
            target_row.shift_date = s_in.shift_date
            target_row.on_duty_start_at = s_in.on_duty_start_utc
            target_row.first_drive_departure_at = s_in.first_drive_departure_utc
            target_row.last_drive_return_at = s_in.last_drive_return_utc
            target_row.off_duty_at = s_in.off_duty_utc
            target_row.driving_seconds = s_in.driving_seconds
            target_row.break_seconds = s_in.break_seconds
            target_row.speeding_seconds = s_in.speeding_seconds
            target_row.on_duty_seconds = s_in.on_duty_seconds
            target_row.speed_tracked_seconds = s_in.speed_tracked_seconds
            target_row.displayed_speeding_pct = s_in.displayed_speeding_pct
            target_row.duty_record_incomplete = s_in.duty_record_incomplete
            target_row.quality_codes_json = [c.value for c in s_in.quality_codes]
            target_row.data_notes_sanitized = s_in.data_notes_sanitized
            target_row.samsara_shift_id = clean_sid
            target_row.last_updated_batch_id = valid_batch_id
            target_row.version = int(target_row.version) + 1
            target_row.updated_at = now_utc
            updated_records.append((target_row, before_snapshot))

    # Flush all shift inserts and updates first so DB IDs & new versions are materialized.
    if inserted_rows or updated_records:
        await session.flush()

    seq_by_key: dict[str, int] = {}
    revision_rows: list[SamsaraShiftRevisionORM] = []

    for shift_row in inserted_rows:
        logical_key = str(shift_row.natural_shift_key)
        _assert_no_provisional_token(logical_key, "logical_shift_key")
        seq_no = seq_by_key.get(logical_key, 0) + 1
        seq_by_key[logical_key] = seq_no
        rev = SamsaraShiftRevisionORM(
            batch_id=valid_batch_id,
            logical_shift_key=logical_key,
            sequence_no=seq_no,
            operation="insert",
            before_json=None,
            after_json=serialize_shift_record_snapshot(shift_row),
            resulting_version=int(shift_row.version),
        )
        session.add(rev)
        revision_rows.append(rev)

    for target_row, before_snapshot in updated_records:
        logical_key = str(target_row.natural_shift_key)
        _assert_no_provisional_token(logical_key, "logical_shift_key")
        seq_no = seq_by_key.get(logical_key, 0) + 1
        seq_by_key[logical_key] = seq_no
        rev = SamsaraShiftRevisionORM(
            batch_id=valid_batch_id,
            logical_shift_key=logical_key,
            sequence_no=seq_no,
            operation="update",
            before_json=before_snapshot,
            after_json=serialize_shift_record_snapshot(target_row),
            resulting_version=int(target_row.version),
        )
        session.add(rev)
        revision_rows.append(rev)

    if revision_rows:
        await session.flush()

    return StagedShiftRevisionsWriteResult(
        inserted_shift_ids=tuple(int(r.id) for r in inserted_rows),
        updated_shift_ids=tuple(int(r.id) for r, _ in updated_records),
        revision_ids=tuple(int(rev.id) for rev in revision_rows),
    )


async def stage_import_summaries_in_session(
    session: AsyncSession,
    *,
    batch_id: int,
    driver_summaries: Sequence[SamsaraDriverSummaryDTO],
    hub_summaries: Sequence[SamsaraHubSummaryDTO],
    auth_context: AuthContext | None,
) -> StagedSummariesWriteResult:
    """Persists sanitized CSV 1 driver summaries & CSV 3 hub summaries (flush only, NO commit).

    Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL and preserves exact
    `validation_result` verbatim (never launders `mismatched` to `validated`).
    """
    require_explicit_manager(auth_context)
    valid_batch_id = _require_positive_batch_id(batch_id)

    drv_rows: list[SamsaraDriverSummaryORM] = []
    for summary in driver_summaries:
        if not isinstance(summary, SamsaraDriverSummaryDTO):
            raise TypeError(
                f"Expected SamsaraDriverSummaryDTO, got {type(summary).__name__}."
            )
        resolved_key: str | None = None
        if summary.resolved_identity is not None:
            resolved_key = summary.resolved_identity.canonical_key
            _assert_no_provisional_token(resolved_key, "resolved_driver_key")

        covered_fp = (
            _clean_optional_bounded_text(
                summary.covered_row_fingerprint,
                "covered_row_fingerprint",
                max_len=MAX_DIGEST_LEN,
            )
            if summary.validation_result is SummaryValidationResult.VALIDATED
            else None
        )
        raw_meta: dict[str, Any] = {}
        if summary.external_samsara_id:
            raw_meta["external_samsara_id"] = summary.external_samsara_id
        if summary.data_notes_sanitized:
            raw_meta["data_notes_sanitized"] = summary.data_notes_sanitized

        drv_orm = SamsaraDriverSummaryORM(
            batch_id=valid_batch_id,
            source_identity_key=_clean_bounded_text(
                summary.source_identity_key,
                "source_identity_key",
                max_len=MAX_SOURCE_KEY_LEN,
            ),
            source_driver_name=_clean_bounded_text(
                summary.source_driver_name,
                "source_driver_name",
                max_len=MAX_SOURCE_LABEL_LEN,
            ),
            resolved_driver_key=resolved_key,
            driver_status=_clean_bounded_text(
                summary.driver_status,
                "driver_status",
                max_len=MAX_DRIVER_STATUS_LEN,
            ),
            window_start_date=summary.reporting_window.start_date,
            window_end_date=summary.reporting_window.end_date,
            total_shifts_worked=summary.total_shifts_worked,
            total_drive_seconds=summary.total_drive_seconds,
            avg_drive_seconds=summary.avg_drive_seconds,
            avg_on_duty_seconds=summary.avg_on_duty_seconds,
            avg_break_seconds=summary.avg_break_seconds,
            total_speeding_seconds=summary.total_speeding_seconds,
            pooled_speeding_pct=summary.pooled_speeding_pct,
            speeding_pct_precision=summary.pooled_speeding_precision,
            shifts_gte_6h=summary.shifts_gte_6h,
            pct_meeting_6h30_target=summary.pct_meeting_6h30_target,
            shifts_lt_6h=summary.shifts_lt_6h,
            shifts_lt_4h=summary.shifts_lt_4h,
            validation_result=summary.validation_result.value,
            covered_row_fingerprint=covered_fp,
            raw_summary_json=raw_meta,
        )
        session.add(drv_orm)
        drv_rows.append(drv_orm)

    if drv_rows:
        await session.flush()

    hub_rows: list[SamsaraHubSummaryORM] = []
    for hub in hub_summaries:
        if not isinstance(hub, SamsaraHubSummaryDTO):
            raise TypeError(f"Expected SamsaraHubSummaryDTO, got {type(hub).__name__}.")
        val_delta_meta: dict[str, Any] = {
            "validation_result": hub.validation_result.value,
            "validation_delta": (
                str(hub.validation_delta) if hub.validation_delta is not None else None
            ),
            "duration_seconds": hub.duration_seconds,
        }
        hub_orm = SamsaraHubSummaryORM(
            batch_id=valid_batch_id,
            metric_name=_clean_bounded_text(
                hub.metric_name,
                "metric_name",
                max_len=MAX_HUB_METRIC_LEN,
            ),
            value_text=_clean_bounded_text(
                hub.value_text,
                "value_text",
                max_len=MAX_HUB_VALUE_TEXT_LEN,
            ),
            numeric_value=hub.numeric_value,
            unit=hub.unit[:MAX_HUB_UNIT_LEN],
            basis_note=hub.basis_note,
            validation_delta_json=val_delta_meta,
        )
        session.add(hub_orm)
        hub_rows.append(hub_orm)

    if hub_rows:
        await session.flush()

    return StagedSummariesWriteResult(
        driver_summary_ids=tuple(int(r.id) for r in drv_rows),
        hub_summary_ids=tuple(int(r.id) for r in hub_rows),
    )


# ==============================================================================
# ROW 26d — SESSION-BOUND BATCH FINALIZATION (FLUSH ONLY)
# ==============================================================================


def _coerce_json_safe_value(value: object) -> Any:
    """Recursively converts tuples/mappings into plain JSON-serializable structures."""
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for raw_key, item in value.items():
            if not isinstance(raw_key, str) or not raw_key.strip():
                raise ValueError("JSON object keys must be non-empty strings.")
            out[raw_key.strip()] = _coerce_json_safe_value(item)
        return out
    if isinstance(value, tuple):
        return [_coerce_json_safe_value(item) for item in value]
    if isinstance(value, list):
        return [_coerce_json_safe_value(item) for item in value]
    return value


def _sanitize_yellow_acknowledgements_payload(
    payload: Mapping[str, object] | None,
) -> dict[str, Any]:
    """Validates and converts yellow acknowledgement metadata to a strict JSON dict."""
    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        raise TypeError(
            "yellow_acknowledgements_payload must be a Mapping or None, "
            f"got {type(payload).__name__}."
        )
    coerced = _coerce_json_safe_value(payload)
    assert isinstance(coerced, dict)
    try:
        json.dumps(coerced, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "yellow_acknowledgements_payload must be strictly JSON-serializable "
            f"without NaN/Inf: {exc}"
        ) from exc
    return coerced


def _require_non_negative_optional_count(
    value: int | None,
    field_name: str,
) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(
            f"{field_name} must be an int or None, got {type(value).__name__}."
        )
    if value < 0:
        raise ValueError(f"{field_name} must be >= 0, got {value}.")
    return value


@dataclass(frozen=True)
class FinalizedImportBatchResult:
    """Flushed (uncommitted) finalized batch metadata for Row `26d`."""

    batch_id: int
    status: str
    committed_at_utc: datetime
    version: int
    yellow_acknowledgements: Mapping[str, object] = field(
        default_factory=lambda: MappingProxyType({})
    )


async def finalize_import_batch_in_session(
    session: AsyncSession,
    *,
    batch_id: int,
    committed_at_utc: datetime,
    yellow_acknowledgements_payload: Mapping[str, object] | None = None,
    inserted_shift_count: int | None = None,
    updated_shift_count: int | None = None,
    unchanged_shift_count: int | None = None,
    skipped_shift_count: int | None = None,
    auth_context: AuthContext | None,
) -> FinalizedImportBatchResult:
    """Transitions a staged `preview` batch row to `committed` inside `session` (flush only).

    - Enforces `require_explicit_manager(auth_context)` BEFORE ANY SQL.
    - Locks the target `SamsaraImportBatchORM` row (`with_for_update()`), verifies it is in
      `status='preview'`, sets `status='committed'`, `committed_at`, and non-null
      `yellow_acknowledgements_json` (`{}` when no yellow issues existed), and flushes so
      `uq_samsara_import_batches_active_committed` is enforced and committed summaries are
      visible to `append_ranking_snapshot_in_session` inside the same transaction.
    - NEVER commits on its own.
    """
    require_explicit_manager(auth_context)
    valid_batch_id = _require_positive_batch_id(batch_id)
    if not isinstance(committed_at_utc, datetime):
        raise TypeError(
            "committed_at_utc must be a timezone-aware datetime, "
            f"got {type(committed_at_utc).__name__}."
        )
    if committed_at_utc.tzinfo is None or committed_at_utc.utcoffset() is None:
        raise ValueError("committed_at_utc must be timezone-aware.")
    normalized_committed_at = committed_at_utc.astimezone(UTC)

    clean_yellow = _sanitize_yellow_acknowledgements_payload(
        yellow_acknowledgements_payload
    )
    ins_cnt = _require_non_negative_optional_count(
        inserted_shift_count, "inserted_shift_count"
    )
    upd_cnt = _require_non_negative_optional_count(
        updated_shift_count, "updated_shift_count"
    )
    unch_cnt = _require_non_negative_optional_count(
        unchanged_shift_count, "unchanged_shift_count"
    )
    skip_cnt = _require_non_negative_optional_count(
        skipped_shift_count, "skipped_shift_count"
    )

    stmt = (
        select(SamsaraImportBatchORM)
        .where(SamsaraImportBatchORM.id == valid_batch_id)
        .with_for_update()
    )
    batch_row = (await session.execute(stmt)).scalars().first()
    if batch_row is None:
        raise ValueError(f"SamsaraImportBatchORM id={valid_batch_id} not found.")
    if batch_row.status != ImportBatchStatus.PREVIEW.value:
        raise ValueError(
            f"Cannot finalize SamsaraImportBatchORM id={valid_batch_id} from "
            f"status={batch_row.status!r}; expected 'preview'."
        )

    batch_row.status = ImportBatchStatus.COMMITTED.value
    batch_row.committed_at = normalized_committed_at
    batch_row.yellow_acknowledgements_json = clean_yellow
    if ins_cnt is not None:
        batch_row.inserted_shift_count = ins_cnt
    if upd_cnt is not None:
        batch_row.updated_shift_count = upd_cnt
    if unch_cnt is not None:
        batch_row.unchanged_shift_count = unch_cnt
    if skip_cnt is not None:
        batch_row.skipped_shift_count = skip_cnt

    await session.flush()

    return FinalizedImportBatchResult(
        batch_id=int(batch_row.id),
        status=str(batch_row.status),
        committed_at_utc=normalized_committed_at,
        version=int(batch_row.version),
        yellow_acknowledgements=MappingProxyType(dict(clean_yellow)),
    )


# ==============================================================================
# ROW 27b — SESSION-BOUND SHIFT & BATCH REVERSAL PRIMITIVES (FLUSH ONLY)
# ==============================================================================

_REVERSAL_SQL_IN_CHUNK_SIZE: int = 500


def _parse_optional_snapshot_utc(value: object, field_name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            f"Snapshot field {field_name!r} must be an ISO string or None."
        )
    parsed = datetime.fromisoformat(value.strip())
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def apply_shift_record_snapshot_to_row(
    row: SamsaraShiftRecordORM,
    snapshot: Mapping[str, Any],
    *,
    updated_at_utc: datetime,
) -> None:
    """Restores a `SamsaraShiftRecordORM` in-place from a canonical `before_json` snapshot.

    Exact symmetric inverse of `serialize_shift_record_snapshot`: restores all shift
    metrics, timestamps, `source_import_batch_id`, `last_updated_batch_id`, and `version`
    while preserving `row.id` so linked `PerformanceExceptionORM` FKs remain intact.
    """
    if not isinstance(snapshot, Mapping) or not snapshot:
        raise ValueError("snapshot must be a non-empty Mapping.")
    if not isinstance(updated_at_utc, datetime) or (
        updated_at_utc.tzinfo is None or updated_at_utc.utcoffset() is None
    ):
        raise ValueError("updated_at_utc must be a timezone-aware datetime.")

    raw_disp = snapshot["displayed_speeding_pct"]
    restored_disp = Decimal(str(raw_disp)) if raw_disp is not None else None
    raw_on_duty = snapshot["on_duty_seconds"]
    raw_tracked = snapshot["speed_tracked_seconds"]

    row.canonical_driver_key = str(snapshot["canonical_driver_key"])
    row.shift_date = date.fromisoformat(str(snapshot["shift_date"]))
    row.on_duty_start_at = _parse_optional_snapshot_utc(
        snapshot["on_duty_start_at"], "on_duty_start_at"
    )
    row.first_drive_departure_at = _parse_optional_snapshot_utc(
        snapshot["first_drive_departure_at"], "first_drive_departure_at"
    )
    row.last_drive_return_at = _parse_optional_snapshot_utc(
        snapshot["last_drive_return_at"], "last_drive_return_at"
    )
    row.off_duty_at = _parse_optional_snapshot_utc(
        snapshot["off_duty_at"], "off_duty_at"
    )
    row.driving_seconds = int(snapshot["driving_seconds"])
    row.break_seconds = int(snapshot["break_seconds"])
    row.speeding_seconds = int(snapshot["speeding_seconds"])
    row.on_duty_seconds = int(raw_on_duty) if raw_on_duty is not None else None
    row.speed_tracked_seconds = int(raw_tracked) if raw_tracked is not None else None
    row.displayed_speeding_pct = restored_disp
    row.duty_record_incomplete = bool(snapshot["duty_record_incomplete"])
    row.quality_codes_json = [str(c) for c in (snapshot["quality_codes_json"] or ())]
    row.data_notes_sanitized = (
        str(snapshot["data_notes_sanitized"])
        if snapshot["data_notes_sanitized"] is not None
        else None
    )
    row.samsara_shift_id = (
        str(snapshot["samsara_shift_id"])
        if snapshot["samsara_shift_id"] is not None
        else None
    )
    row.natural_shift_key = str(snapshot["natural_shift_key"])
    row.source_import_batch_id = int(snapshot["source_import_batch_id"])
    row.last_updated_batch_id = int(snapshot["last_updated_batch_id"])
    row.version = int(snapshot["version"])
    row.updated_at = updated_at_utc.astimezone(UTC)


@dataclass(frozen=True)
class AppliedShiftReversalsResult:
    """Flushed (uncommitted) shift restoration & deletion counts for Row `27b`."""

    deleted_shift_ids: tuple[int, ...] = ()
    restored_shift_ids: tuple[int, ...] = ()
    unlinked_exception_count: int = 0


@dataclass(frozen=True)
class RolledBackImportBatchResult:
    """Flushed (uncommitted) rolled-back batch metadata for Row `27b`."""

    batch_id: int
    status: str
    rolled_back_at_utc: datetime
    rolled_back_by: str
    version: int


async def apply_batch_shift_reversals_in_session(
    session: AsyncSession,
    *,
    batch_id: int,
    revisions: Sequence[SamsaraShiftRevisionORM],
    auth_context: AuthContext | None,
) -> AppliedShiftReversalsResult:
    """Applies shift restorations and owned-insert deletions inside `session` (flush only).

    - Enforces `require_explicit_manager(auth_context)` and `batch_id >= 1` BEFORE ANY SQL.
    - Locks affected `SamsaraShiftRecordORM` rows via `.with_for_update()`.
    - Processes `revisions` in reverse `(sequence_no DESC, id DESC)` order.
    - Explicitly nulls `PerformanceExceptionORM.samsara_shift_record_id` BEFORE deleting
      owned inserted shift rows (identical `SET NULL` preservation across SQLite & PG,
      preserving every exception row, `logical_shift_key`, notes, flags, and audit log).
    - NEVER commits on its own.
    """
    require_explicit_manager(auth_context)
    valid_batch_id = _require_positive_batch_id(batch_id)
    if not revisions:
        return AppliedShiftReversalsResult()

    ordered_revs = sorted(
        revisions,
        key=lambda r: (int(r.sequence_no), int(r.id)),
        reverse=True,
    )
    unique_keys = list(
        dict.fromkeys(str(rev.logical_shift_key) for rev in ordered_revs)
    )

    locked_by_key: dict[str, SamsaraShiftRecordORM] = {}
    for idx in range(0, len(unique_keys), _REVERSAL_SQL_IN_CHUNK_SIZE):
        key_chunk = unique_keys[idx : idx + _REVERSAL_SQL_IN_CHUNK_SIZE]
        rows = (
            (
                await session.execute(
                    select(SamsaraShiftRecordORM)
                    .where(SamsaraShiftRecordORM.natural_shift_key.in_(key_chunk))
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        for s_row in rows:
            locked_by_key[str(s_row.natural_shift_key)] = s_row

    now_utc = datetime.now(UTC)
    restored_ids_ordered: list[int] = []
    deleted_ids_ordered: list[int] = []
    deleted_id_set: set[int] = set()

    for rev in ordered_revs:
        if int(rev.batch_id) != valid_batch_id:
            raise ValueError(
                f"Revision id={rev.id} belongs to batch_id={rev.batch_id}, "
                f"expected batch_id={valid_batch_id}."
            )
        l_key = str(rev.logical_shift_key)
        target_row = locked_by_key.get(l_key)
        if target_row is None:
            raise ValueError(
                f"Target SamsaraShiftRecordORM missing during reversal for key={l_key!r}."
            )
        row_id = int(target_row.id)
        if rev.operation == "update":
            if not isinstance(rev.before_json, Mapping) or not rev.before_json:
                raise ValueError(
                    f"Update revision id={rev.id} is missing valid before_json."
                )
            apply_shift_record_snapshot_to_row(
                target_row,
                rev.before_json,
                updated_at_utc=now_utc,
            )
            if row_id not in restored_ids_ordered:
                restored_ids_ordered.append(row_id)
        elif rev.operation == "insert":
            if row_id not in deleted_id_set:
                deleted_id_set.add(row_id)
                deleted_ids_ordered.append(row_id)
        else:
            raise ValueError(
                f"Unsupported revision operation {rev.operation!r} on revision id={rev.id}."
            )

    # Flush in-place update restorations before unlinking & deleting owned inserts.
    if restored_ids_ordered:
        await session.flush()

    unlinked_exception_count = 0
    if deleted_ids_ordered:
        for idx in range(0, len(deleted_ids_ordered), _REVERSAL_SQL_IN_CHUNK_SIZE):
            id_chunk = deleted_ids_ordered[idx : idx + _REVERSAL_SQL_IN_CHUNK_SIZE]
            # Explicitly SET NULL on linked performance exceptions BEFORE deleting shifts
            # so SQLite (even without PRAGMA foreign_keys=ON) and PG behave identically.
            unlink_res = await session.execute(
                update(PerformanceExceptionORM)
                .where(PerformanceExceptionORM.samsara_shift_record_id.in_(id_chunk))
                .values(samsara_shift_record_id=None)
                .execution_options(synchronize_session="fetch")
            )
            unlinked_exception_count += int(getattr(unlink_res, "rowcount", 0) or 0)

            await session.execute(
                delete(SamsaraShiftRecordORM)
                .where(SamsaraShiftRecordORM.id.in_(id_chunk))
                .execution_options(synchronize_session="fetch")
            )
        await session.flush()

    final_restored = tuple(
        r_id for r_id in restored_ids_ordered if r_id not in deleted_id_set
    )
    return AppliedShiftReversalsResult(
        deleted_shift_ids=tuple(deleted_ids_ordered),
        restored_shift_ids=final_restored,
        unlinked_exception_count=unlinked_exception_count,
    )


async def mark_import_batch_rolled_back_in_session(
    session: AsyncSession,
    *,
    batch_id: int,
    rolled_back_at_utc: datetime,
    auth_context: AuthContext | None,
) -> RolledBackImportBatchResult:
    """Transitions a locked `committed` batch row to `rolled_back` inside `session` (flush only)."""
    ctx = require_explicit_manager(auth_context)
    valid_batch_id = _require_positive_batch_id(batch_id)
    if not isinstance(rolled_back_at_utc, datetime):
        raise TypeError(
            "rolled_back_at_utc must be a timezone-aware datetime, "
            f"got {type(rolled_back_at_utc).__name__}."
        )
    if rolled_back_at_utc.tzinfo is None or rolled_back_at_utc.utcoffset() is None:
        raise ValueError("rolled_back_at_utc must be timezone-aware.")
    normalized_rb_at = rolled_back_at_utc.astimezone(UTC)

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
        raise ValueError(f"SamsaraImportBatchORM id={valid_batch_id} not found.")
    if batch_row.status != ImportBatchStatus.COMMITTED.value:
        raise ValueError(
            f"Cannot mark SamsaraImportBatchORM id={valid_batch_id} rolled_back from "
            f"status={batch_row.status!r}; expected 'committed'."
        )

    actor = format_manager_actor(ctx)
    batch_row.status = ImportBatchStatus.ROLLED_BACK.value
    batch_row.rolled_back_at = normalized_rb_at
    batch_row.rolled_back_by = actor
    batch_row.version = int(batch_row.version) + 1
    await session.flush()

    return RolledBackImportBatchResult(
        batch_id=int(batch_row.id),
        status=str(batch_row.status),
        rolled_back_at_utc=normalized_rb_at,
        rolled_back_by=actor,
        version=int(batch_row.version),
    )
