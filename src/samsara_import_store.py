"""Read-only Samsara import reference loader (`D-014h`, Row 25a).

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

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, TypeVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.attendance_time import coerce_db_utc_datetime
from src.auth import AuthContext, format_manager_actor, require_explicit_manager
from src.database import (
    DriverProfileORM,
    PerformanceArchivedDriverORM,
    SamsaraDriverMappingORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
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
    SamsaraShiftRecordDTO,
)
from src.performance_store import _shift_orm_to_dto
from src.samsara_csv import (
    ArchivedDriverRef,
    IdentityReferenceData,
    SavedDriverMappingRef,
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


class ImportBatchStatus(StrEnum):
    """Canonical lifecycle states matching `ck_samsara_import_batches_status`."""

    PREVIEW = "preview"
    COMMITTED = "committed"
    ROLLED_BACK = "rolled_back"


__all__ = [
    "CommittedBatchDigestRef",
    "IdentityWriteOperation",
    "IdentityWritePlan",
    "ImportBatchStatus",
    "ImportReferenceState",
    "SessionFactory",
    "StagedIdentityWritesResult",
    "find_active_committed_batch_by_digest_in_session",
    "load_import_reference_state",
    "load_import_reference_state_in_session",
    "normalize_archived_driver_label",
    "plan_identity_decision_writes_in_session",
    "stage_identity_write_plan_in_session",
    "stage_import_batch_row_in_session",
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
