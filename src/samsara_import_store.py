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

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import TypeVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.attendance_time import coerce_db_utc_datetime
from src.auth import AuthContext, require_explicit_manager
from src.database import (
    DriverProfileORM,
    PerformanceArchivedDriverORM,
    SamsaraDriverMappingORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    get_db_session,
    init_db,
)
from src.models import DRIVER_NAME_ALIASES
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    SamsaraShiftRecordDTO,
)
from src.performance_store import _shift_orm_to_dto
from src.samsara_csv import (
    ArchivedDriverRef,
    IdentityReferenceData,
    SavedDriverMappingRef,
)

_T = TypeVar("_T")
SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]

__all__ = [
    "CommittedBatchDigestRef",
    "ImportReferenceState",
    "SessionFactory",
    "load_import_reference_state",
    "load_import_reference_state_in_session",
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
