"""Lower-layer schedule metadata & serialized grid decoding (`R07`).

Strict layer contract (`docs/SCORECARD_STEPS.md`):
- Lives below BOTH `src/ranking_store.py` and `src/performance_store.py`.
- Zero `streamlit`, zero `src/ranking_*`, zero `src/performance_*`, zero
  `src/swap_routes`, zero `src/attendance_service`, zero `src/ui`, and zero `app`
  imports.
- Emits structured diagnostics with ONLY event type, source table, and a safe
  identifier (never raw field values, raw JSON payloads, driver names, or notes).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from src.database import PAYLOAD_JSON_KEY, ActiveScheduleMetadataORM
from src.models import (
    _extract_called_out_driver,
    _is_called_out_cell,
    is_synthetic_slot_status,
    normalize_driver_name,
    normalize_raw_shift,
)

logger = logging.getLogger(__name__)

SlotKey = tuple[str, str, str]  # (calendar_date_iso, driver_lower, base_shift)

EVENT_INVALID_META_JSON_PAYLOAD: str = "invalid_meta_json_payload"
EVENT_INVALID_WEEK_START: str = "invalid_week_start"

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:=\[\]#-]{1,64}$")


@dataclass(frozen=True)
class GridCallOutSlot:
    """Grid-only call-out detail extracted from a serialized schedule cell."""

    driver_name: str
    vehicle_id: str
    raw_shift: str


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
    wk_start_raw = cycle_raw.get("week1_start")
    if not isinstance(wk_start_raw, str) or len(wk_start_raw.strip()) < 10:
        _record_diagnostic_skip(
            EVENT_INVALID_WEEK_START,
            source_table=source_table,
            record_id=record_id,
            diagnostic_counts=diagnostic_counts,
        )
        return 1
    try:
        wk_start = date.fromisoformat(wk_start_raw.strip()[:10])
    except ValueError:
        _record_diagnostic_skip(
            EVENT_INVALID_WEEK_START,
            source_table=source_table,
            record_id=record_id,
            diagnostic_counts=diagnostic_counts,
        )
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


__all__ = [
    "EVENT_INVALID_META_JSON_PAYLOAD",
    "EVENT_INVALID_WEEK_START",
    "GridCallOutSlot",
    "SlotKey",
    "decode_meta_json_payload",
    "ingest_serialized_block_dict",
    "ingest_serialized_grid_slots",
]
