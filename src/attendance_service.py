"""Tier 2 Service Layer: Attendance, Call-Out & Tardiness Analytics and PostgreSQL CRUD."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, TypeVar
from zoneinfo import ZoneInfo

import streamlit as st
from sqlalchemy import and_, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import AuthContext, require_manager
from src.database import (
    CycleDateConfigORM,
    TardinessRecordORM,
    get_db_session,
    init_db,
)
from src.history_store import run_async
from src.models import (
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    _extract_called_out_driver,
    _is_called_out_cell,
    _ordinal,
    get_hub_today,
    is_synthetic_slot_status,
    normalize_driver_name,
    normalize_raw_shift,
)
from src.schedule_manager import _get_published_schedule_blocks
from src.serialization import _reconstruct_schedule_from_history_record
from src.swap_routes import (
    CallOutRecordResponse,
    _execute_list_call_out_records,
)

logger = logging.getLogger(__name__)

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


def _pacific_today() -> date:
    """Returns the current operational calendar date in `America/Los_Angeles`."""
    return get_hub_today()


# ==============================================================================
# 1. TARDINESS ASYNC DATABASE CRUD (DISPATCH MANAGER ONLY)
# ==============================================================================


async def _db_record_tardiness(
    calendar_date_iso: str,
    driver_name: str,
    vehicle_id: str,
    shift_key: str,
    day_idx: int = 0,
    day_label: str = "",
    week_of: str = "",
    notes: str = "",
    *,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
) -> dict[str, Any]:
    """
    Inserts or updates an internal tardiness record in `tardiness_records`.
    Requires Dispatch Manager authorization and uses UTC `TIMESTAMPTZ` timestamps.
    """
    require_manager(auth_context)
    if session is None:
        await init_db()

    norm_drv = normalize_driver_name(driver_name)
    iso_clean = calendar_date_iso[:10]

    if not day_label:
        try:
            dt_obj = date.fromisoformat(iso_clean)
            day_label = f"{dt_obj.strftime('%a')} {_ordinal(dt_obj.day)}"
        except ValueError:
            day_label = iso_clean

    async def _run(db: AsyncSession) -> dict[str, Any]:
        resolved_week_of = week_of
        if not resolved_week_of:
            cd_orm = await db.get(CycleDateConfigORM, 1)
            resolved_week_of = (
                cd_orm.week1_start.isoformat() if cd_orm is not None else iso_clean
            )

        stmt = (
            select(TardinessRecordORM)
            .where(
                and_(
                    TardinessRecordORM.calendar_date == iso_clean,
                    func.lower(TardinessRecordORM.driver) == norm_drv.lower(),
                    TardinessRecordORM.vehicle == vehicle_id,
                    TardinessRecordORM.shift == shift_key,
                )
            )
            .with_for_update()
        )
        existing = (await db.execute(stmt)).scalars().first()
        now_utc = datetime.now(UTC)
        if existing is not None:
            existing.notes = notes.strip() or existing.notes
            existing.created_at = now_utc
            tardy_orm = existing
        else:
            tardy_orm = TardinessRecordORM(
                week_of=resolved_week_of,
                day_idx=int(day_idx),
                day_label=day_label,
                calendar_date=iso_clean,
                vehicle=vehicle_id,
                shift=shift_key,
                driver=norm_drv,
                notes=notes.strip(),
                created_at=now_utc,
            )
            db.add(tardy_orm)

        if session is None:
            await db.commit()
            await db.refresh(tardy_orm)
        else:
            await db.flush()
            await db.refresh(tardy_orm)
        return tardy_orm.to_dict()

    if session is not None:
        return await _run(session)
    async with get_db_session() as new_session:
        return await _run(new_session)


async def _db_list_tardiness_records(
    *,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
) -> list[dict[str, Any]]:
    """Loads all persisted `TardinessRecordORM` rows from PostgreSQL (Dispatch Manager only)."""
    require_manager(auth_context)
    if session is None:
        await init_db()

    async def _run(db: AsyncSession) -> list[dict[str, Any]]:
        stmt = select(TardinessRecordORM).order_by(
            TardinessRecordORM.calendar_date.desc(),
            TardinessRecordORM.id.desc(),
        )
        rows = (await db.execute(stmt)).scalars().all()
        return [r.to_dict() for r in rows]

    if session is not None:
        return await _run(session)
    async with get_db_session() as new_session:
        return await _run(new_session)


async def _db_delete_tardiness_record(
    calendar_date_iso: str,
    driver_name: str,
    vehicle_id: str,
    shift_key: str,
    *,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
) -> None:
    """Deletes a single tardiness record from PostgreSQL (Dispatch Manager only)."""
    require_manager(auth_context)
    if session is None:
        await init_db()

    norm_drv = normalize_driver_name(driver_name)

    async def _run(db: AsyncSession) -> None:
        await db.execute(
            delete(TardinessRecordORM).where(
                and_(
                    TardinessRecordORM.calendar_date == calendar_date_iso[:10],
                    func.lower(TardinessRecordORM.driver) == norm_drv.lower(),
                    TardinessRecordORM.vehicle == vehicle_id,
                    TardinessRecordORM.shift == shift_key,
                )
            )
        )
        if session is None:
            await db.commit()
        else:
            await db.flush()

    if session is not None:
        await _run(session)
    else:
        async with get_db_session() as new_session:
            await _run(new_session)


# ==============================================================================
# 2. SCHEDULE BLOCK COLLECTION & ROLLING 60-DAY ANALYTICS ENGINE (MANAGER ONLY)
# ==============================================================================


def _collect_all_schedule_blocks_for_analytics(
    *,
    auth_context: AuthContext | None = None,
) -> list[tuple[str, ScheduleResult, bool]]:
    """Collects active, stacked, and archived schedule blocks for rolling window coverage."""
    require_manager(auth_context)

    published = _get_published_schedule_blocks()
    collected: list[tuple[str, ScheduleResult, bool]] = []
    seen_week_starts: set[str] = set()

    for _b_id, b_lbl, b_res, _ in published:
        wk_iso = b_res.cycle_dates.week1_start.isoformat()
        seen_week_starts.add(wk_iso)
        collected.append((b_lbl, b_res, True))

    history_records = st.session_state.get("history_records", [])
    ext_snapshots = st.session_state.get("archive_snapshots_map", {})
    base_fleet = st.session_state.get("fleet", [])
    base_drivers = st.session_state.get("drivers", [])
    base_sys_params = st.session_state.get("system_params") or SystemConstraintParams()
    base_config = st.session_state.get("config") or SolverConfig()

    for rec in history_records:
        try:
            h_res = _reconstruct_schedule_from_history_record(
                rec,
                ext_snapshots=ext_snapshots,
                base_fleet=base_fleet,
                base_drivers=base_drivers,
                base_sys_params=base_sys_params,
                base_config=base_config,
            )
            wk_iso = h_res.cycle_dates.week1_start.isoformat()
            if wk_iso not in seen_week_starts:
                seen_week_starts.add(wk_iso)
                collected.append((rec.cycle_label, h_res, False))
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            logger.warning(
                "Skipping historical cycle record %s during analytics collection: %s",
                getattr(rec, "record_id", "unknown"),
                exc,
            )
            continue

    return collected


def _find_driver_shift_on_date(
    driver_name: str,
    target_iso_date: str,
    all_blocks: list[tuple[str, ScheduleResult, bool]],
    *,
    auth_context: AuthContext | None = None,
) -> dict[str, Any] | None:
    """Finds a driver's scheduled shift on `target_iso_date` across any schedule block."""
    require_manager(auth_context)

    norm_target = normalize_driver_name(driver_name).lower()
    iso_clean = target_iso_date[:10]

    for source_lbl, b_res, is_live in all_blocks:
        wk_of = b_res.cycle_dates.week1_start.isoformat()
        for day_idx, _wk_num, day_label, iso_date in b_res.cycle_dates.day_labels:
            if iso_date[:10] != iso_clean:
                continue
            for (t_k, v_k, s_k), raw_occ in b_res.grid_lookup.items():
                if t_k != day_idx:
                    continue
                occ_str = str(raw_occ or "").strip()
                if is_synthetic_slot_status(occ_str) and not _is_called_out_cell(
                    occ_str
                ):
                    continue
                cell_drv = (
                    _extract_called_out_driver(occ_str)
                    if _is_called_out_cell(occ_str)
                    else normalize_driver_name(occ_str)
                )
                if cell_drv.lower() == norm_target:
                    return {
                        "calendar_date": iso_clean,
                        "day_idx": int(day_idx),
                        "day_label": day_label,
                        "week_of": wk_of,
                        "vehicle": str(v_k),
                        "shift_key": str(s_k),
                        "base_shift": normalize_raw_shift(s_k),
                        "source_label": source_lbl,
                        "is_live": bool(is_live),
                        "block_res": b_res,
                    }
    return None


def _get_driver_scheduled_dates_list(
    driver_name: str,
    all_blocks: list[tuple[str, ScheduleResult, bool]],
    window_days: int = 90,
    *,
    auth_context: AuthContext | None = None,
) -> list[dict[str, Any]]:
    """
    Returns all scheduled shifts for `driver_name` across live and historical blocks,
    keyed by `(calendar_date, base_shift)` so same-day double shifts are preserved.
    """
    require_manager(auth_context)

    norm_target = normalize_driver_name(driver_name).lower()
    today_dt = _pacific_today()
    start_cutoff_dt = today_dt - timedelta(days=max(1, int(window_days) - 1))

    by_date_shift: dict[tuple[str, str], dict[str, Any]] = {}
    for source_lbl, b_res, is_live in all_blocks:
        wk_of = b_res.cycle_dates.week1_start.isoformat()
        for day_idx, _wk_num, day_label, iso_date in b_res.cycle_dates.day_labels:
            try:
                cur_dt = date.fromisoformat(iso_date[:10])
            except ValueError:
                continue
            if cur_dt < start_cutoff_dt and not is_live:
                continue

            for (t_k, v_k, s_k), raw_occ in b_res.grid_lookup.items():
                if t_k != day_idx:
                    continue
                occ_str = str(raw_occ or "").strip()
                if is_synthetic_slot_status(occ_str) and not _is_called_out_cell(
                    occ_str
                ):
                    continue
                if _is_called_out_cell(occ_str):
                    cell_drv = _extract_called_out_driver(occ_str)
                    status_tag = "🚨 Marked Called Out"
                else:
                    cell_drv = normalize_driver_name(occ_str)
                    status_tag = "🟢 Scheduled"

                if cell_drv.lower() == norm_target:
                    iso_clean = iso_date[:10]
                    base_shf = normalize_raw_shift(s_k)
                    by_date_shift.setdefault(
                        (iso_clean, base_shf),
                        {
                            "calendar_date": iso_clean,
                            "day_idx": int(day_idx),
                            "day_label": day_label,
                            "week_of": wk_of,
                            "vehicle": str(v_k),
                            "shift_key": str(s_k),
                            "base_shift": base_shf,
                            "source_label": source_lbl,
                            "is_live": bool(is_live),
                            "status_tag": status_tag,
                            "block_res": b_res,
                        },
                    )
    return sorted(
        by_date_shift.values(),
        key=lambda x: (x["calendar_date"], x["base_shift"]),
        reverse=True,
    )


def _compute_rolling_callout_metrics(
    window_days: int = 60,
    include_future_cycle_days: bool = False,
    *,
    auth_context: AuthContext | None = None,
) -> dict[str, Any]:
    """
    Computes rolling 60-day statistics for both Call-Outs and Tardiness (Dispatch Manager only).
    - Uses `America/Los_Angeles` operational dates for rolling window cutoffs.
    - Keys shift maps by `(calendar_date, driver_lower, base_shift)` so same-day multi-shift
      assignments, call-outs, and tardies never clobber one another.
    - Includes former drivers present in historical blocks or incident ledgers in fleet totals
      and `driver_rows`.
    """
    ctx = require_manager(auth_context)

    today_dt = _pacific_today()
    start_cutoff_dt = today_dt - timedelta(days=max(1, int(window_days) - 1))

    all_blocks = _collect_all_schedule_blocks_for_analytics(auth_context=ctx)
    primary_res: ScheduleResult = st.session_state.schedule_result

    max_published_dt = max(
        (b_res.cycle_dates.week2_end for _, b_res, is_live in all_blocks if is_live),
        default=today_dt,
    )
    end_cutoff_dt = (
        max(today_dt, max_published_dt) if include_future_cycle_days else today_dt
    )

    db_callouts: list[CallOutRecordResponse] = run_async(
        _execute_list_call_out_records(auth_context=ctx)
    )
    db_tardies: list[dict[str, Any]] = run_async(
        _db_list_tardiness_records(auth_context=ctx)
    )

    # Keyed by (calendar_date_iso, driver_lower, base_shift) to support multi-shift days
    scheduled_by_slot: dict[tuple[str, str, str], dict[str, str]] = {}
    callout_by_slot: dict[tuple[str, str, str], dict[str, Any]] = {}
    tardy_by_slot: dict[tuple[str, str, str], dict[str, Any]] = {}

    for source_lbl, b_res, _ in all_blocks:
        for day_idx, _wk_num, day_label, iso_date in b_res.cycle_dates.day_labels:
            cal_iso = iso_date[:10]
            try:
                cur_dt = date.fromisoformat(cal_iso)
            except ValueError:
                continue
            if not (start_cutoff_dt <= cur_dt <= end_cutoff_dt):
                continue

            for (t_k, v_k, s_k), raw_occ in b_res.grid_lookup.items():
                if t_k != day_idx:
                    continue
                occ_str = str(raw_occ or "").strip()
                if is_synthetic_slot_status(occ_str) and not _is_called_out_cell(
                    occ_str
                ):
                    continue

                base_shf = normalize_raw_shift(s_k)
                if _is_called_out_cell(occ_str):
                    co_drv = _extract_called_out_driver(occ_str)
                    if co_drv:
                        key = (cal_iso, co_drv.lower(), base_shf)
                        scheduled_by_slot.setdefault(
                            key,
                            {
                                "calendar_date": cal_iso,
                                "day_label": day_label,
                                "driver": co_drv,
                                "vehicle": v_k,
                                "shift": base_shf,
                                "shift_key": s_k,
                                "source": source_lbl,
                            },
                        )
                        callout_by_slot.setdefault(
                            key,
                            {
                                "id": None,
                                "incident_type": "Call-Out",
                                "calendar_date": cal_iso,
                                "day_label": day_label,
                                "week_of": b_res.cycle_dates.week1_start.isoformat(),
                                "day_idx": day_idx,
                                "driver": co_drv,
                                "vehicle": v_k,
                                "shift": base_shf,
                                "shift_key": s_k,
                                "SlotAction": "Marked on Grid",
                                "notes": "Marked Called Out on Schedule Grid",
                            },
                        )
                else:
                    norm_drv = normalize_driver_name(occ_str)
                    if norm_drv:
                        key = (cal_iso, norm_drv.lower(), base_shf)
                        scheduled_by_slot.setdefault(
                            key,
                            {
                                "calendar_date": cal_iso,
                                "day_label": day_label,
                                "driver": norm_drv,
                                "vehicle": v_k,
                                "shift": base_shf,
                                "shift_key": s_k,
                                "source": source_lbl,
                            },
                        )

    for co_rec in db_callouts:
        cal_iso = co_rec.calendarDate[:10]
        try:
            co_dt = date.fromisoformat(cal_iso)
        except ValueError:
            continue
        if not (start_cutoff_dt <= co_dt <= end_cutoff_dt):
            continue

        norm_drv = normalize_driver_name(co_rec.driver)
        base_shf = normalize_raw_shift(co_rec.shift)
        key = (cal_iso, norm_drv.lower(), base_shf)

        scheduled_by_slot[key] = {
            "calendar_date": cal_iso,
            "day_label": co_rec.dayLabel,
            "driver": norm_drv,
            "vehicle": co_rec.vehicle,
            "shift": base_shf,
            "shift_key": co_rec.shift,
            "source": f"Cycle {co_rec.weekOf}",
        }
        callout_by_slot[key] = {
            "id": co_rec.id,
            "incident_type": "Call-Out",
            "calendar_date": cal_iso,
            "day_label": co_rec.dayLabel,
            "week_of": co_rec.weekOf,
            "day_idx": co_rec.dayIdx,
            "driver": norm_drv,
            "vehicle": co_rec.vehicle,
            "shift": base_shf,
            "shift_key": co_rec.shift,
            "SlotAction": (
                "Vacated to OPEN SHIFT"
                if co_rec.vacatedToOpen
                else "Kept Marked as Called Out"
            ),
            "notes": co_rec.notes or "",
            "created_at": co_rec.createdAt,
        }

    for td_rec in db_tardies:
        cal_iso = str(td_rec["calendarDate"])[:10]
        try:
            td_dt = date.fromisoformat(cal_iso)
        except ValueError:
            continue
        if not (start_cutoff_dt <= td_dt <= end_cutoff_dt):
            continue

        norm_drv = normalize_driver_name(str(td_rec["driver"]))
        base_shf = normalize_raw_shift(str(td_rec["shift"]))
        key = (cal_iso, norm_drv.lower(), base_shf)

        scheduled_by_slot.setdefault(
            key,
            {
                "calendar_date": cal_iso,
                "day_label": str(td_rec["dayLabel"]),
                "driver": norm_drv,
                "vehicle": str(td_rec["vehicle"]),
                "shift": base_shf,
                "shift_key": str(td_rec["shift"]),
                "source": f"Cycle {td_rec['weekOf']}",
            },
        )
        tardy_by_slot[key] = {
            "id": td_rec["id"],
            "incident_type": "Tardy",
            "calendar_date": cal_iso,
            "day_label": str(td_rec["dayLabel"]),
            "week_of": str(td_rec["weekOf"]),
            "day_idx": int(td_rec["dayIdx"]),
            "driver": norm_drv,
            "vehicle": str(td_rec["vehicle"]),
            "shift": base_shf,
            "shift_key": str(td_rec["shift"]),
            "SlotAction": "Internal Tardy Log (No Schedule Change)",
            "notes": str(td_rec.get("notes") or ""),
            "created_at": str(td_rec.get("createdAt") or ""),
        }

    # Build ordered list of active roster drivers plus any former drivers seen in the window
    active_roster_lower: set[str] = set()
    driver_entries: list[tuple[str, str, bool]] = []
    for d_prof in primary_res.driver_profiles:
        active_roster_lower.add(d_prof.name.strip().lower())
        is_inactive = d_prof.status.strip().lower() == "inactive"
        driver_entries.append((d_prof.name, d_prof.shift_type, is_inactive))

    former_display_names: dict[str, str] = {}
    former_shift_votes: dict[str, dict[str, int]] = {}
    for _map in (scheduled_by_slot, callout_by_slot, tardy_by_slot):
        for (_cal, drv_lower, shf), item in _map.items():
            raw_drv_name = normalize_driver_name(str(item["driver"]))
            if not raw_drv_name or is_synthetic_slot_status(raw_drv_name):
                continue
            if drv_lower not in active_roster_lower:
                former_display_names.setdefault(drv_lower, raw_drv_name)
                votes = former_shift_votes.setdefault(
                    drv_lower, {"Morning": 0, "Afternoon": 0}
                )
                votes["Morning" if shf == "Morning" else "Afternoon"] += 1

    for drv_lower in sorted(former_display_names.keys()):
        votes = former_shift_votes.get(drv_lower, {"Morning": 0, "Afternoon": 0})
        inferred_window = (
            "Afternoon" if votes["Afternoon"] > votes["Morning"] else "Morning"
        )
        driver_entries.append((former_display_names[drv_lower], inferred_window, True))

    driver_rows: list[dict[str, Any]] = []
    fleet_scheduled = 0
    fleet_callouts = 0
    fleet_tardies = 0
    morning_scheduled = 0
    morning_callouts = 0
    morning_tardies = 0
    afternoon_scheduled = 0
    afternoon_callouts = 0
    afternoon_tardies = 0

    for d_name, shift_window, is_former in driver_entries:
        d_lower = d_name.lower()
        d_sched_items = [
            v for (_dt, drv, _shf), v in scheduled_by_slot.items() if drv == d_lower
        ]
        d_co_items = [
            v for (_dt, drv, _shf), v in callout_by_slot.items() if drv == d_lower
        ]
        d_td_items = [
            v for (_dt, drv, _shf), v in tardy_by_slot.items() if drv == d_lower
        ]

        sched_cnt = len(d_sched_items)
        co_cnt = len(d_co_items)
        td_cnt = len(d_td_items)
        worked_cnt = max(0, sched_cnt - co_cnt)
        co_pct = (co_cnt / sched_cnt * 100.0) if sched_cnt > 0 else 0.0
        rel_pct = 100.0 - co_pct if sched_cnt > 0 else 100.0
        td_pct = (td_cnt / worked_cnt * 100.0) if worked_cnt > 0 else 0.0
        ontime_pct = max(0.0, 100.0 - td_pct) if worked_cnt > 0 else 100.0

        fleet_scheduled += sched_cnt
        fleet_callouts += co_cnt
        fleet_tardies += td_cnt

        for item in d_sched_items:
            if item["shift"] == "Morning":
                morning_scheduled += 1
            else:
                afternoon_scheduled += 1
        for item in d_co_items:
            if item["shift"] == "Morning":
                morning_callouts += 1
            else:
                afternoon_callouts += 1
        for item in d_td_items:
            if item["shift"] == "Morning":
                morning_tardies += 1
            else:
                afternoon_tardies += 1

        co_dates_formatted = [
            f"{item['calendar_date']} ({item['day_label']} • {item['shift']} • Van {item['vehicle']}"
            + (f" — {item['notes']}" if item.get("notes") else "")
            + ")"
            for item in sorted(
                d_co_items, key=lambda x: (x["calendar_date"], x["shift"]), reverse=True
            )
        ]
        td_dates_formatted = [
            f"{item['calendar_date']} ({item['day_label']} • {item['shift']} • Van {item['vehicle']}"
            + (f" — {item['notes']}" if item.get("notes") else "")
            + ")"
            for item in sorted(
                d_td_items, key=lambda x: (x["calendar_date"], x["shift"]), reverse=True
            )
        ]

        window_badge = (
            f"☀️ {shift_window}" if shift_window == "Morning" else f"🌇 {shift_window}"
        )
        if is_former:
            window_badge = f"{window_badge} (Former)"

        driver_rows.append(
            {
                "Driver": d_name,
                "Shift Window": window_badge,
                "Scheduled Shifts": sched_cnt,
                "Shifts Worked": worked_cnt,
                "Call-Outs": co_cnt,
                "Call-Out %": round(co_pct, 1),
                "Tardies": td_cnt,
                "Tardy %": round(td_pct, 1),
                "Attendance Reliability %": round(rel_pct, 1),
                "On-Time %": round(ontime_pct, 1),
                "Call-Out Dates & Notes": (
                    ", ".join(co_dates_formatted) if co_dates_formatted else "— None"
                ),
                "Tardy Dates & Notes": (
                    ", ".join(td_dates_formatted) if td_dates_formatted else "— None"
                ),
            }
        )

    fleet_worked = max(0, fleet_scheduled - fleet_callouts)
    fleet_co_pct = (
        (fleet_callouts / fleet_scheduled * 100.0) if fleet_scheduled > 0 else 0.0
    )
    fleet_rel_pct = 100.0 - fleet_co_pct if fleet_scheduled > 0 else 100.0
    fleet_td_pct = (fleet_tardies / fleet_worked * 100.0) if fleet_worked > 0 else 0.0
    fleet_ontime_pct = max(0.0, 100.0 - fleet_td_pct) if fleet_worked > 0 else 100.0

    am_co_pct = (
        (morning_callouts / morning_scheduled * 100.0) if morning_scheduled > 0 else 0.0
    )
    pm_co_pct = (
        (afternoon_callouts / afternoon_scheduled * 100.0)
        if afternoon_scheduled > 0
        else 0.0
    )

    all_callout_events = sorted(
        callout_by_slot.values(),
        key=lambda x: (x["calendar_date"], x["shift"]),
        reverse=True,
    )
    all_tardy_events = sorted(
        tardy_by_slot.values(),
        key=lambda x: (x["calendar_date"], x["shift"]),
        reverse=True,
    )
    combined_events = sorted(
        all_callout_events + all_tardy_events,
        key=lambda x: (x["calendar_date"], x["shift"], x["incident_type"]),
        reverse=True,
    )

    return {
        "start_cutoff": start_cutoff_dt.isoformat(),
        "end_cutoff": end_cutoff_dt.isoformat(),
        "window_days": window_days,
        "fleet_scheduled": fleet_scheduled,
        "fleet_worked": fleet_worked,
        "fleet_callouts": fleet_callouts,
        "fleet_co_pct": round(fleet_co_pct, 2),
        "fleet_rel_pct": round(fleet_rel_pct, 2),
        "fleet_tardies": fleet_tardies,
        "fleet_td_pct": round(fleet_td_pct, 2),
        "fleet_ontime_pct": round(fleet_ontime_pct, 2),
        "morning_scheduled": morning_scheduled,
        "morning_callouts": morning_callouts,
        "morning_tardies": morning_tardies,
        "am_co_pct": round(am_co_pct, 2),
        "afternoon_scheduled": afternoon_scheduled,
        "afternoon_callouts": afternoon_callouts,
        "afternoon_tardies": afternoon_tardies,
        "pm_co_pct": round(pm_co_pct, 2),
        "driver_rows": driver_rows,
        "callout_events": all_callout_events,
        "tardy_events": all_tardy_events,
        "combined_events": combined_events,
    }


# ==============================================================================
# 3. DEFAULT DATE / BLOCK SELECTION HELPERS (FLEET HUB TIME)
# ==============================================================================

_T = TypeVar("_T")


def _coerce_item_date(raw_val: Any) -> date | None:
    """Coerces a date, datetime, or ISO date string into a `date`, or returns None."""
    if raw_val is None:
        return None
    if isinstance(raw_val, datetime):
        return raw_val.date()
    if isinstance(raw_val, date):
        return raw_val
    if isinstance(raw_val, str):
        cleaned = raw_val.strip()
        if len(cleaned) >= 10:
            try:
                return date.fromisoformat(cleaned[:10])
            except ValueError:
                return None
    return None


def find_default_shift_index_for_date(
    items: Sequence[_T],
    target_date: date | None = None,
    date_getter: Callable[[_T], Any] | None = None,
) -> int:
    """
    Returns the index in `items` matching `target_date` (defaulting to `get_hub_today()`).
    If no exact match exists, falls back to the closest shift by absolute day delta,
    breaking ties by earliest occurrence in `items`. Returns 0 if `items` is empty
    or no dates can be parsed.
    """
    if not items:
        return 0

    resolved_target = _coerce_item_date(target_date) or get_hub_today()
    getter: Callable[[_T], Any] = (
        date_getter if date_getter is not None else (lambda x: x)
    )

    best_idx = 0
    best_delta: int | None = None

    for idx, item in enumerate(items):
        try:
            raw_dt = getter(item)
        except (KeyError, TypeError, AttributeError, IndexError, ValueError):
            continue
        item_dt = _coerce_item_date(raw_dt)
        if item_dt is None:
            continue
        if item_dt == resolved_target:
            return idx
        delta = abs((item_dt - resolved_target).days)
        if best_delta is None or delta < best_delta:
            best_delta = delta
            best_idx = idx

    return best_idx


def find_default_block_index_for_date(
    blocks: Sequence[Any],
    target_date: date | None = None,
) -> int:
    """
    Returns the index of the published schedule block whose cycle window contains
    `target_date` (defaulting to `get_hub_today()`). Falls back to the closest
    block by day distance if none contains `target_date`, or 0 if `blocks` is empty.
    """
    if not blocks:
        return 0

    resolved_target = _coerce_item_date(target_date) or get_hub_today()
    best_idx = 0
    best_dist: int | None = None

    for idx, blk in enumerate(blocks):
        b_res = blk[2] if isinstance(blk, (tuple, list)) and len(blk) >= 3 else blk
        cycle_dates = getattr(b_res, "cycle_dates", None)
        if cycle_dates is None:
            continue
        start_dt = _coerce_item_date(getattr(cycle_dates, "week1_start", None))
        end_dt = _coerce_item_date(getattr(cycle_dates, "week2_end", None))
        if start_dt is None or end_dt is None:
            continue
        if start_dt <= resolved_target <= end_dt:
            return idx
        dist = min(
            abs((resolved_target - start_dt).days), abs((resolved_target - end_dt).days)
        )
        if best_dist is None or dist < best_dist:
            best_dist = dist
            best_idx = idx

    return best_idx
