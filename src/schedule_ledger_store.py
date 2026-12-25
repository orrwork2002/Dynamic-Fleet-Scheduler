"""Lower-layer schedule metadata, decoding & same-session ledger loaders (`R07`–`R09`).

Strict layer contract (`docs/SCORECARD_STEPS.md`):
- Lives below BOTH `src/ranking_store.py` and `src/performance_store.py`.
- Zero `streamlit`, zero `src/ranking_*`, zero `src/performance_*`, zero
  `src/swap_routes`, zero `src/attendance_service`, zero `src/ui`, and zero `app`
  imports.
- Never commits or rolls back a caller-owned `AsyncSession`.
- Enforces `require_explicit_manager(auth_context)` BEFORE any SQL query.
- Emits structured diagnostics with ONLY event type, source table, and a safe
  identifier (never raw field values, raw JSON payloads, driver names, or notes).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload, selectinload

from src.attendance_time import coerce_db_utc_datetime
from src.auth import AuthContext, require_explicit_manager
from src.database import (
    ARCHIVE_SNAPSHOTS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    CallOutRecordORM,
    CycleDateConfigORM,
    HistoricalCycleRecordORM,
    SystemConstraintParamsORM,
    TardinessRecordORM,
)
from src.models import (
    _extract_called_out_driver,
    _is_called_out_cell,
    is_synthetic_slot_status,
    normalize_driver_name,
    normalize_raw_shift,
)
from src.serialization import _parse_start_date_from_cycle_label

logger = logging.getLogger(__name__)

SlotKey = tuple[str, str, str]  # (calendar_date_iso, driver_lower, base_shift)

EVENT_INVALID_ASSIGNMENT_DATE: str = "invalid_assignment_date"
EVENT_INVALID_CALLOUT_DATE: str = "invalid_callout_date"
EVENT_INVALID_META_JSON_PAYLOAD: str = "invalid_meta_json_payload"
EVENT_INVALID_TARDINESS_DATE: str = "invalid_tardiness_date"
EVENT_INVALID_WEEK_START: str = "invalid_week_start"

ALL_HISTORY_START_DATE: date = date.min
ALL_HISTORY_END_DATE: date = date.max

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:=\[\]#-]{1,64}$")


@dataclass(frozen=True)
class GridCallOutSlot:
    """Grid-only call-out detail extracted from a serialized schedule cell."""

    driver_name: str
    vehicle_id: str
    raw_shift: str


@dataclass(frozen=True)
class ScheduleSlotsSnapshot:
    """Canonical schedule slots collected across all 5 DB schedule sources."""

    scheduled_slots: dict[SlotKey, str]
    grid_callout_slots: dict[SlotKey, GridCallOutSlot]
    ingested_archive_record_ids: frozenset[str]
    diagnostic_counts: dict[str, int]


@dataclass(frozen=True)
class ResolvedAttendanceEvent:
    """Resolved per-slot call-out or tardiness fact from the authoritative ledgers."""

    event_kind: Literal["callout", "tardiness"]
    driver_name: str
    shift_date: date
    base_shift: str
    is_excused: bool
    incident_category: str
    record_id: int | None = None
    scheduled_vehicle_id: str | None = None
    scheduled_shift_key: str | None = None
    scheduled_start_utc: datetime | None = None
    cancelled_at_utc: datetime | None = None
    notice_minutes: int | None = None
    actual_arrival_utc: datetime | None = None
    minutes_late: int | None = None
    notes: str | None = None
    created_at_utc: datetime | None = None
    updated_at_utc: datetime | None = None


@dataclass(frozen=True)
class ScheduleAttendanceLedgerSnapshot:
    """Canonical schedule slots + resolved per-slot call-out & tardiness ledgers."""

    scheduled_slots: dict[SlotKey, str]
    grid_callout_slots: dict[SlotKey, GridCallOutSlot]
    callout_events_by_slot: dict[SlotKey, ResolvedAttendanceEvent]
    tardiness_events_by_slot: dict[SlotKey, ResolvedAttendanceEvent]
    ingested_archive_record_ids: frozenset[str]
    diagnostic_counts: dict[str, int]


def _safe_diagnostic_identifier(value: str | int | None) -> str:
    """Returns a safe log identifier, redacting any value containing raw/untrusted text."""
    if value is None:
        return "unknown"
    text = str(value).strip()
    if text and _SAFE_ID_RE.fullmatch(text):
        return text
    return "redacted_id"


def _record_diagnostic_skip(
    event: str,
    *,
    source_table: str,
    record_id: str | int | None,
    diagnostic_counts: dict[str, int] | None = None,
) -> None:
    """Logs a safe structured diagnostic warning and increments `diagnostic_counts`."""
    safe_event = _safe_diagnostic_identifier(event)
    safe_table = _safe_diagnostic_identifier(source_table)
    safe_id = _safe_diagnostic_identifier(record_id)
    logger.warning(
        "event=%s source_table=%s record_id=%s",
        safe_event,
        safe_table,
        safe_id,
    )
    if diagnostic_counts is not None:
        diagnostic_counts[safe_event] = diagnostic_counts.get(safe_event, 0) + 1


def parse_iso_ledger_date(
    raw_value: object,
    *,
    event: str,
    source_table: str,
    record_id: str | int | None,
    diagnostic_counts: dict[str, int] | None = None,
) -> date | None:
    """Parses an ISO `YYYY-MM-DD` date prefix, emitting a safe diagnostic warning on failure."""
    if not isinstance(raw_value, str):
        _record_diagnostic_skip(
            event,
            source_table=source_table,
            record_id=record_id,
            diagnostic_counts=diagnostic_counts,
        )
        return None
    cal_iso = raw_value.strip()[:10]
    if len(cal_iso) < 10:
        _record_diagnostic_skip(
            event,
            source_table=source_table,
            record_id=record_id,
            diagnostic_counts=diagnostic_counts,
        )
        return None
    try:
        return date.fromisoformat(cal_iso)
    except ValueError:
        _record_diagnostic_skip(
            event,
            source_table=source_table,
            record_id=record_id,
            diagnostic_counts=diagnostic_counts,
        )
        return None


def decode_meta_json_payload(
    meta_row: ActiveScheduleMetadataORM | None,
    *,
    diagnostic_counts: dict[str, int] | None = None,
) -> dict[str, Any] | None:
    """Decodes an `ActiveScheduleMetadataORM.grid_lookup_serialized` payload safely."""
    if meta_row is None or not meta_row.grid_lookup_serialized:
        return None
    raw_dict = dict(meta_row.grid_lookup_serialized)
    if PAYLOAD_JSON_KEY in raw_dict:
        try:
            decoded = json.loads(raw_dict[PAYLOAD_JSON_KEY])
        except (TypeError, ValueError):
            _record_diagnostic_skip(
                EVENT_INVALID_META_JSON_PAYLOAD,
                source_table="active_schedule_metadata",
                record_id=meta_row.id,
                diagnostic_counts=diagnostic_counts,
            )
            return None
        if not isinstance(decoded, dict):
            _record_diagnostic_skip(
                EVENT_INVALID_META_JSON_PAYLOAD,
                source_table="active_schedule_metadata",
                record_id=meta_row.id,
                diagnostic_counts=diagnostic_counts,
            )
            return None
        return decoded
    return raw_dict


def ingest_serialized_grid_slots(
    grid_serialized: Mapping[str, Any],
    week1_start: date,
    *,
    start_date: date,
    end_date: date,
    scheduled_slots: dict[SlotKey, str],
    grid_callout_slots: dict[SlotKey, GridCallOutSlot],
) -> None:
    """Collects scheduled and grid-only called-out shift slots within `[start_date, end_date]`."""
    for raw_key, raw_occ in grid_serialized.items():
        parts = str(raw_key).split("|")
        if len(parts) != 3 or not parts[0].strip().lstrip("-").isdigit():
            continue
        day_idx = int(parts[0].strip())
        if day_idx < 0:
            continue
        cal_dt = week1_start + timedelta(days=day_idx)
        if not (start_date <= cal_dt <= end_date):
            continue

        occ_str = str(raw_occ or "").strip()
        if not occ_str or (
            is_synthetic_slot_status(occ_str) and not _is_called_out_cell(occ_str)
        ):
            continue

        cal_iso = cal_dt.isoformat()
        veh_str = parts[1].strip()
        raw_shift_str = parts[2].strip()
        base_shift = normalize_raw_shift(raw_shift_str)
        if _is_called_out_cell(occ_str):
            co_drv = normalize_driver_name(_extract_called_out_driver(occ_str)).strip()
            if not co_drv:
                continue
            slot_key: SlotKey = (cal_iso, co_drv.lower(), base_shift)
            scheduled_slots.setdefault(slot_key, co_drv)
            grid_callout_slots.setdefault(
                slot_key,
                GridCallOutSlot(
                    driver_name=co_drv,
                    vehicle_id=veh_str,
                    raw_shift=raw_shift_str,
                ),
            )
        else:
            norm_drv = normalize_driver_name(occ_str).strip()
            if not norm_drv:
                continue
            slot_key = (cal_iso, norm_drv.lower(), base_shift)
            scheduled_slots.setdefault(slot_key, norm_drv)


def ingest_serialized_block_dict(
    block: Mapping[str, Any],
    *,
    start_date: date,
    end_date: date,
    scheduled_slots: dict[SlotKey, str],
    grid_callout_slots: dict[SlotKey, GridCallOutSlot],
    source_table: str = "active_schedule_metadata",
    record_id: str | int | None = None,
    diagnostic_counts: dict[str, int] | None = None,
) -> int:
    """Ingests one serialized schedule block, diagnosing invalid `week1_start` safely.

    Returns `0` when `week1_start` is valid and `1` when the block is skipped due to
    a missing or malformed `week1_start`.
    """
    cycle_raw = block.get("cycle_dates")
    if not isinstance(cycle_raw, Mapping):
        _record_diagnostic_skip(
            EVENT_INVALID_WEEK_START,
            source_table=source_table,
            record_id=record_id,
            diagnostic_counts=diagnostic_counts,
        )
        return 1
    wk_start = parse_iso_ledger_date(
        cycle_raw.get("week1_start"),
        event=EVENT_INVALID_WEEK_START,
        source_table=source_table,
        record_id=record_id,
        diagnostic_counts=diagnostic_counts,
    )
    if wk_start is None:
        return 1

    grid_raw = block.get("grid_lookup_serialized")
    if isinstance(grid_raw, Mapping):
        ingest_serialized_grid_slots(
            grid_raw,
            wk_start,
            start_date=start_date,
            end_date=end_date,
            scheduled_slots=scheduled_slots,
            grid_callout_slots=grid_callout_slots,
        )
    return 0


async def load_schedule_slots_in_session(
    session: AsyncSession,
    *,
    start_date: date,
    end_date: date,
    auth_context: AuthContext | None,
) -> ScheduleSlotsSnapshot:
    """Loads canonical schedule slots across all 5 DB sources in one session (`R08`).

    - Enforces `require_explicit_manager(auth_context)` BEFORE any SQL query.
    - Never commits or rolls back the caller-owned `session`.
    - Loads `AssignmentRecordORM`, `CycleDateConfigORM(1)`, `ActiveScheduleMetadataORM(1, 3, 4)`,
      and `HistoricalCycleRecordORM` fallback once per read, using
      `selectinload(grid_cell_rows)` + `noload(driver_stat_rows)` so ZERO
      `historical_driver_stats` queries fire.
    - Preserves inclusive `[start_date, end_date]` boundaries, first-seen display labels,
      `GridCallOutSlot` vehicle/shift details, and `id=4` archive precedence.
    - Emits safe structured diagnostics (zero raw field values or PII) on malformed
      `AssignmentRecordORM.calendar_date` or metadata payloads.
    """
    require_explicit_manager(auth_context)
    if (
        not isinstance(start_date, date)
        or isinstance(start_date, datetime)
        or not isinstance(end_date, date)
        or isinstance(end_date, datetime)
    ):
        raise TypeError("start_date and end_date must be datetime.date instances.")
    if start_date > end_date:
        raise ValueError(
            f"start_date ({start_date.isoformat()}) must be <= "
            f"end_date ({end_date.isoformat()})."
        )

    start_iso = start_date.isoformat()
    end_iso = end_date.isoformat()
    scheduled_slots: dict[SlotKey, str] = {}
    grid_callout_slots: dict[SlotKey, GridCallOutSlot] = {}
    diagnostic_counts: dict[str, int] = {}

    # 1. Primary active schedule assignments
    assign_rows = (
        (
            await session.execute(
                select(AssignmentRecordORM)
                .where(
                    AssignmentRecordORM.calendar_date >= start_iso,
                    AssignmentRecordORM.calendar_date <= end_iso,
                )
                .order_by(AssignmentRecordORM.id.asc())
            )
        )
        .scalars()
        .all()
    )
    for rec in assign_rows:
        cal_dt = parse_iso_ledger_date(
            rec.calendar_date,
            event=EVENT_INVALID_ASSIGNMENT_DATE,
            source_table="assignment_records",
            record_id=rec.id,
            diagnostic_counts=diagnostic_counts,
        )
        if cal_dt is None:
            continue
        if not (start_date <= cal_dt <= end_date):
            continue
        raw_drv = str(rec.driver or "").strip()
        if not raw_drv or is_synthetic_slot_status(raw_drv):
            continue
        norm_drv = normalize_driver_name(raw_drv).strip()
        if not norm_drv:
            continue
        slot_key: SlotKey = (
            cal_dt.isoformat(),
            norm_drv.lower(),
            normalize_raw_shift(rec.shift),
        )
        scheduled_slots.setdefault(slot_key, norm_drv)

    # 2. Primary grid metadata (id=1), stacked published blocks (id=3), and
    #    archived cycle snapshots (id=4)
    cycle_cfg = await session.get(CycleDateConfigORM, 1)
    meta_rows = (
        (
            await session.execute(
                select(ActiveScheduleMetadataORM).where(
                    ActiveScheduleMetadataORM.id.in_(
                        (
                            PRIMARY_ACTIVE_META_ID,
                            STACKED_BLOCKS_META_ID,
                            ARCHIVE_SNAPSHOTS_META_ID,
                        )
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    meta_by_id = {int(r.id): r for r in meta_rows}

    primary_meta = meta_by_id.get(PRIMARY_ACTIVE_META_ID)
    if (
        primary_meta is not None
        and cycle_cfg is not None
        and isinstance(primary_meta.grid_lookup_serialized, Mapping)
    ):
        ingest_serialized_grid_slots(
            primary_meta.grid_lookup_serialized,
            cycle_cfg.week1_start,
            start_date=start_date,
            end_date=end_date,
            scheduled_slots=scheduled_slots,
            grid_callout_slots=grid_callout_slots,
        )

    stacked_wrapper = decode_meta_json_payload(
        meta_by_id.get(STACKED_BLOCKS_META_ID),
        diagnostic_counts=diagnostic_counts,
    )
    if isinstance(stacked_wrapper, Mapping) and isinstance(
        stacked_wrapper.get("blocks"), list
    ):
        for blk_idx, blk in enumerate(stacked_wrapper["blocks"]):
            if isinstance(blk, Mapping):
                ingest_serialized_block_dict(
                    blk,
                    start_date=start_date,
                    end_date=end_date,
                    scheduled_slots=scheduled_slots,
                    grid_callout_slots=grid_callout_slots,
                    source_table="active_schedule_metadata",
                    record_id=f"id={STACKED_BLOCKS_META_ID}:block[{blk_idx}]",
                    diagnostic_counts=diagnostic_counts,
                )

    ingested_archive_record_ids: set[str] = set()
    archive_map = decode_meta_json_payload(
        meta_by_id.get(ARCHIVE_SNAPSHOTS_META_ID),
        diagnostic_counts=diagnostic_counts,
    )
    if isinstance(archive_map, Mapping):
        nested_snapshots = archive_map.get("snapshots")
        snapshot_entries: Mapping[str, Any] = (
            nested_snapshots if isinstance(nested_snapshots, Mapping) else archive_map
        )
        for rec_id, snap in snapshot_entries.items():
            if isinstance(snap, Mapping):
                ingested_archive_record_ids.add(str(rec_id))
                ingest_serialized_block_dict(
                    snap,
                    start_date=start_date,
                    end_date=end_date,
                    scheduled_slots=scheduled_slots,
                    grid_callout_slots=grid_callout_slots,
                    source_table="active_schedule_metadata",
                    record_id=f"id={ARCHIVE_SNAPSHOTS_META_ID}:{rec_id}",
                    diagnostic_counts=diagnostic_counts,
                )

    # 3. HistoricalCycleRecordORM fallback for archived cycles without an id=4 snapshot.
    # Suppress `driver_stat_rows` selectinload so ZERO `historical_driver_stats` SQL fires.
    hist_stmt = select(HistoricalCycleRecordORM).options(
        selectinload(HistoricalCycleRecordORM.grid_cell_rows),
        noload(HistoricalCycleRecordORM.driver_stat_rows),
    )
    if ingested_archive_record_ids:
        hist_stmt = hist_stmt.where(
            HistoricalCycleRecordORM.record_id.not_in(
                sorted(ingested_archive_record_ids)
            )
        )
    hist_stmt = hist_stmt.order_by(HistoricalCycleRecordORM.record_id.asc())
    hist_rows = (await session.execute(hist_stmt)).scalars().all()
    for hist in hist_rows:
        if hist.record_id in ingested_archive_record_ids:
            continue
        hist_grid: dict[str, str] = (
            {
                f"{c.day_idx}|{c.vehicle_id}|{c.shift}": c.assigned_value
                for c in hist.grid_cell_rows
            }
            if hist.grid_cell_rows
            else dict(hist.grid_lookup_serialized or {})
        )
        if not hist_grid:
            continue
        hist_start = _parse_start_date_from_cycle_label(hist.cycle_label, hist.saved_at)
        ingest_serialized_grid_slots(
            hist_grid,
            hist_start,
            start_date=start_date,
            end_date=end_date,
            scheduled_slots=scheduled_slots,
            grid_callout_slots=grid_callout_slots,
        )

    return ScheduleSlotsSnapshot(
        scheduled_slots=scheduled_slots,
        grid_callout_slots=grid_callout_slots,
        ingested_archive_record_ids=frozenset(ingested_archive_record_ids),
        diagnostic_counts=diagnostic_counts,
    )


async def load_all_schedule_slots_in_session(
    session: AsyncSession,
    *,
    auth_context: AuthContext | None,
) -> ScheduleSlotsSnapshot:
    """Loads canonical schedule slots across all 5 DB sources for unbounded `"All History"` reads.

    Enforces `require_explicit_manager(auth_context)` before any SQL query via
    `load_schedule_slots_in_session` and never commits or rolls back `session`.
    """
    return await load_schedule_slots_in_session(
        session,
        start_date=ALL_HISTORY_START_DATE,
        end_date=ALL_HISTORY_END_DATE,
        auth_context=auth_context,
    )


async def load_schedule_and_attendance_in_session(
    session: AsyncSession,
    *,
    start_date: date,
    end_date: date,
    auth_context: AuthContext | None,
) -> ScheduleAttendanceLedgerSnapshot:
    """Loads canonical schedule slots AND call-out/tardiness ledgers once per session (`R09`).

    - Enforces `require_explicit_manager(auth_context)` BEFORE any SQL query (via
      `load_schedule_slots_in_session`).
    - Never commits or rolls back the caller-owned `session`.
    - Resolves `CallOutRecordORM` and `TardinessRecordORM` ordered by
      `(created_at.asc(), id.asc())` so latest `(created_at, id)` wins deterministically
      per `(calendar_date, driver_lower, base_shift)`.
    - Preserves excused DB overrides over grid-only call-outs, vacated shift attribution,
      inclusive `[start_date, end_date]` endpoints vs just-outside rows, and full
      timing/vehicle/shift metadata for consumer projections.
    - Emits safe structured diagnostics (zero raw values, PII, or notes) on malformed
      call-out or tardiness `calendar_date` values.
    """
    slots_snapshot = await load_schedule_slots_in_session(
        session,
        start_date=start_date,
        end_date=end_date,
        auth_context=auth_context,
    )
    start_iso = start_date.isoformat()
    end_iso = end_date.isoformat()

    scheduled_slots: dict[SlotKey, str] = dict(slots_snapshot.scheduled_slots)
    grid_callout_slots = dict(slots_snapshot.grid_callout_slots)
    diagnostic_counts: dict[str, int] = dict(slots_snapshot.diagnostic_counts)

    # 1. Seed grid-only call-out defaults (overridden below by any authoritative DB row).
    callout_events_by_slot: dict[SlotKey, ResolvedAttendanceEvent] = {}
    for slot_key, co_slot in grid_callout_slots.items():
        cal_iso, _drv_lower, base_shift = slot_key
        callout_events_by_slot[slot_key] = ResolvedAttendanceEvent(
            event_kind="callout",
            driver_name=co_slot.driver_name,
            shift_date=date.fromisoformat(cal_iso),
            base_shift=base_shift,
            is_excused=False,
            incident_category="unexcused_callout",
            record_id=None,
            scheduled_vehicle_id=co_slot.vehicle_id or None,
            scheduled_shift_key=co_slot.raw_shift or None,
        )

    # 2. Authoritative DB call-out ledger (oldest -> newest so latest (created_at, id) wins).
    co_rows = (
        (
            await session.execute(
                select(CallOutRecordORM)
                .where(
                    CallOutRecordORM.calendar_date >= start_iso,
                    CallOutRecordORM.calendar_date <= end_iso,
                )
                .order_by(
                    CallOutRecordORM.created_at.asc(),
                    CallOutRecordORM.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    for co in co_rows:
        cal_dt = parse_iso_ledger_date(
            co.calendar_date,
            event=EVENT_INVALID_CALLOUT_DATE,
            source_table="call_out_records",
            record_id=co.id,
            diagnostic_counts=diagnostic_counts,
        )
        if cal_dt is None or not (start_date <= cal_dt <= end_date):
            continue
        norm_drv = normalize_driver_name(co.driver).strip()
        if not norm_drv:
            continue
        base_shift = normalize_raw_shift(co.shift)
        slot_key = (cal_dt.isoformat(), norm_drv.lower(), base_shift)
        # Vacated shifts remain attributed to the called-out driver in scheduled_slots.
        scheduled_slots[slot_key] = norm_drv
        co_created_utc = coerce_db_utc_datetime(co.created_at)
        callout_events_by_slot[slot_key] = ResolvedAttendanceEvent(
            event_kind="callout",
            driver_name=norm_drv,
            shift_date=cal_dt,
            base_shift=base_shift,
            is_excused=bool(co.is_excused),
            incident_category=str(
                co.incident_category
                or ("excused_other" if co.is_excused else "unexcused_callout")
            ),
            record_id=int(co.id),
            scheduled_vehicle_id=co.vehicle or None,
            scheduled_shift_key=co.shift or None,
            scheduled_start_utc=coerce_db_utc_datetime(co.scheduled_start_time),
            cancelled_at_utc=coerce_db_utc_datetime(co.cancelled_at),
            notice_minutes=(
                int(co.notice_minutes) if co.notice_minutes is not None else None
            ),
            notes=co.notes or None,
            created_at_utc=co_created_utc,
            updated_at_utc=co_created_utc,
        )

    # 3. Authoritative DB tardiness ledger (oldest -> newest so latest (created_at, id) wins).
    tardiness_events_by_slot: dict[SlotKey, ResolvedAttendanceEvent] = {}
    td_rows = (
        (
            await session.execute(
                select(TardinessRecordORM)
                .where(
                    TardinessRecordORM.calendar_date >= start_iso,
                    TardinessRecordORM.calendar_date <= end_iso,
                )
                .order_by(
                    TardinessRecordORM.created_at.asc(),
                    TardinessRecordORM.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    for td in td_rows:
        cal_dt = parse_iso_ledger_date(
            td.calendar_date,
            event=EVENT_INVALID_TARDINESS_DATE,
            source_table="tardiness_records",
            record_id=td.id,
            diagnostic_counts=diagnostic_counts,
        )
        if cal_dt is None or not (start_date <= cal_dt <= end_date):
            continue
        norm_drv = normalize_driver_name(td.driver).strip()
        if not norm_drv:
            continue
        base_shift = normalize_raw_shift(td.shift)
        slot_key = (cal_dt.isoformat(), norm_drv.lower(), base_shift)
        scheduled_slots.setdefault(slot_key, norm_drv)
        td_created_utc = coerce_db_utc_datetime(td.created_at)
        tardiness_events_by_slot[slot_key] = ResolvedAttendanceEvent(
            event_kind="tardiness",
            driver_name=norm_drv,
            shift_date=cal_dt,
            base_shift=base_shift,
            is_excused=bool(td.is_excused),
            incident_category=str(
                td.incident_category
                or ("excused_tardy" if td.is_excused else "unexcused_tardy")
            ),
            record_id=int(td.id),
            scheduled_vehicle_id=td.vehicle or None,
            scheduled_shift_key=td.shift or None,
            scheduled_start_utc=coerce_db_utc_datetime(td.scheduled_start_time),
            actual_arrival_utc=coerce_db_utc_datetime(td.actual_arrival_time),
            minutes_late=(
                int(td.minutes_late) if td.minutes_late is not None else None
            ),
            notes=td.notes or None,
            created_at_utc=td_created_utc,
            updated_at_utc=td_created_utc,
        )

    return ScheduleAttendanceLedgerSnapshot(
        scheduled_slots=scheduled_slots,
        grid_callout_slots=grid_callout_slots,
        callout_events_by_slot=callout_events_by_slot,
        tardiness_events_by_slot=tardiness_events_by_slot,
        ingested_archive_record_ids=slots_snapshot.ingested_archive_record_ids,
        diagnostic_counts=diagnostic_counts,
    )


async def acquire_d008_system_lock(session: AsyncSession) -> None:
    """Acquires the canonical `D-008` outer lock on `SystemConstraintParamsORM(1)`.

    Materializes a default `id = 1` row when absent (fresh `0005` DB or after
    `reset_persistent_app_state()`) inside a dialect-safe savepoint, then
    re-acquires `SELECT ... WHERE id = 1 FOR UPDATE` so every caller holds a real
    row lock under PostgreSQL `READ COMMITTED`.
    """
    existing = (
        await session.execute(
            select(SystemConstraintParamsORM.id)
            .where(SystemConstraintParamsORM.id == 1)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if existing is not None:
        return

    bind = session.get_bind()
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect_name == "sqlite":
        # Use INSERT OR IGNORE on SQLite to avoid both SAVEPOINT-before-DML on
        # aiosqlite and IntegrityError poisoning the active SessionTransaction.
        await session.execute(
            sqlite_insert(SystemConstraintParamsORM)
            .values(id=1)
            .on_conflict_do_nothing(index_elements=["id"])
        )
    else:
        seed_row = SystemConstraintParamsORM(id=1)
        try:
            async with session.begin_nested():
                session.add(seed_row)
                await session.flush()
        except IntegrityError:
            pass

    await session.execute(
        select(SystemConstraintParamsORM.id)
        .where(SystemConstraintParamsORM.id == 1)
        .with_for_update()
    )


__all__ = [
    "ALL_HISTORY_END_DATE",
    "ALL_HISTORY_START_DATE",
    "EVENT_INVALID_ASSIGNMENT_DATE",
    "EVENT_INVALID_CALLOUT_DATE",
    "EVENT_INVALID_META_JSON_PAYLOAD",
    "EVENT_INVALID_TARDINESS_DATE",
    "EVENT_INVALID_WEEK_START",
    "GridCallOutSlot",
    "ResolvedAttendanceEvent",
    "ScheduleAttendanceLedgerSnapshot",
    "ScheduleSlotsSnapshot",
    "SlotKey",
    "acquire_d008_system_lock",
    "decode_meta_json_payload",
    "ingest_serialized_block_dict",
    "ingest_serialized_grid_slots",
    "load_all_schedule_slots_in_session",
    "load_schedule_and_attendance_in_session",
    "load_schedule_slots_in_session",
    "parse_iso_ledger_date",
]
