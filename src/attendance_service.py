"""Tier 2 Service Layer: Attendance, Call-Out & Tardiness Analytics and PostgreSQL CRUD."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import and_, delete, func, select
import streamlit as st

from src.database import (
    CycleDateConfigORM,
    TardinessRecordORM,
    get_db_session,
    init_db,
)
from src.history_store import run_async
from src.models import (
    ScheduleResult,
    _extract_called_out_driver,
    _is_called_out_cell,
    _is_open_or_unassigned_cell,
    _ordinal,
    normalize_driver_name,
    normalize_raw_shift,
)
from src.schedule_manager import _get_published_schedule_blocks
from src.serialization import _reconstruct_schedule_from_history_record
from src.swap_routes import (
    CallOutRecordResponse,
    _execute_list_call_out_records,
)


# ==============================================================================
# 1. TARDINESS ASYNC DATABASE CRUD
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
) -> Dict[str, Any]:
    """Inserts or updates an internal tardiness record in `tardiness_records`."""
    await init_db()
    norm_drv = normalize_driver_name(driver_name)
    iso_clean = calendar_date_iso[:10]

    if not day_label:
        try:
            dt_obj = date.fromisoformat(iso_clean)
            day_label = f"{dt_obj.strftime('%a')} {_ordinal(dt_obj.day)}"
        except Exception:
            day_label = iso_clean

    async with get_db_session() as session:
        if not week_of:
            cd_orm = await session.get(CycleDateConfigORM, 1)
            week_of = cd_orm.week1_start.isoformat() if cd_orm is not None else iso_clean

        stmt = select(TardinessRecordORM).where(
            and_(
                TardinessRecordORM.calendar_date == iso_clean,
                func.lower(TardinessRecordORM.driver) == norm_drv.lower(),
                TardinessRecordORM.vehicle == vehicle_id,
                TardinessRecordORM.shift == shift_key,
            )
        )
        existing = (await session.execute(stmt)).scalars().first()
        if existing is not None:
            existing.notes = notes.strip() or existing.notes
            existing.created_at = datetime.now()
            tardy_orm = existing
        else:
            tardy_orm = TardinessRecordORM(
                week_of=week_of,
                day_idx=int(day_idx),
                day_label=day_label,
                calendar_date=iso_clean,
                vehicle=vehicle_id,
                shift=shift_key,
                driver=norm_drv,
                notes=notes.strip(),
            )
            session.add(tardy_orm)

        await session.commit()
        await session.refresh(tardy_orm)
        return tardy_orm.to_dict()


async def _db_list_tardiness_records() -> List[Dict[str, Any]]:
    """Loads all persisted `TardinessRecordORM` rows from PostgreSQL."""
    await init_db()
    async with get_db_session() as session:
        stmt = select(TardinessRecordORM).order_by(
            TardinessRecordORM.calendar_date.desc(),
            TardinessRecordORM.id.desc(),
        )
        rows = (await session.execute(stmt)).scalars().all()
        return [r.to_dict() for r in rows]


async def _db_delete_tardiness_record(
    calendar_date_iso: str,
    driver_name: str,
    vehicle_id: str,
    shift_key: str,
) -> None:
    """Deletes a single tardiness record from PostgreSQL."""
    await init_db()
    norm_drv = normalize_driver_name(driver_name)
    async with get_db_session() as session:
        await session.execute(
            delete(TardinessRecordORM).where(
                and_(
                    TardinessRecordORM.calendar_date == calendar_date_iso[:10],
                    func.lower(TardinessRecordORM.driver) == norm_drv.lower(),
                    TardinessRecordORM.vehicle == vehicle_id,
                    TardinessRecordORM.shift == shift_key,
                )
            )
        )
        await session.commit()


# ==============================================================================
# 2. SCHEDULE BLOCK COLLECTION & ROLLING 60-DAY ANALYTICS ENGINE
# ==============================================================================


def _collect_all_schedule_blocks_for_analytics() -> List[Tuple[str, ScheduleResult, bool]]:
    """Collects active, stacked, and archived schedule blocks for rolling window coverage."""
    published = _get_published_schedule_blocks()
    collected: List[Tuple[str, ScheduleResult, bool]] = []
    seen_week_starts: Set[str] = set()

    for b_id, b_lbl, b_res, _ in published:
        wk_iso = b_res.cycle_dates.week1_start.isoformat()
        seen_week_starts.add(wk_iso)
        collected.append((b_lbl, b_res, True))

    history_records = st.session_state.get("history_records", [])
    ext_snapshots = st.session_state.get("archive_snapshots_map", {})
    base_fleet = st.session_state.get("fleet", [])
    base_drivers = st.session_state.get("drivers", [])
    base_sys_params = st.session_state.get("system_params")
    base_config = st.session_state.get("config")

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
        except Exception:
            continue

    return collected


def _find_driver_shift_on_date(
    driver_name: str,
    target_iso_date: str,
    all_blocks: List[Tuple[str, ScheduleResult, bool]],
) -> Optional[Dict[str, Any]]:
    """Finds a driver's scheduled shift on `target_iso_date` across any schedule block."""
    norm_target = normalize_driver_name(driver_name).lower()
    iso_clean = target_iso_date[:10]

    for source_lbl, b_res, is_live in all_blocks:
        wk_of = b_res.cycle_dates.week1_start.isoformat()
        for day_idx, wk_num, day_label, iso_date in b_res.cycle_dates.day_labels:
            if iso_date[:10] != iso_clean:
                continue
            for (t_k, v_k, s_k), raw_occ in b_res.grid_lookup.items():
                if t_k != day_idx:
                    continue
                occ_str = str(raw_occ or "").strip()
                if not occ_str or occ_str == "GROUNDED" or _is_open_or_unassigned_cell(occ_str):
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
    all_blocks: List[Tuple[str, ScheduleResult, bool]],
    window_days: int = 90,
) -> List[Dict[str, Any]]:
    """Returns all scheduled dates for `driver_name` across live and historical blocks."""
    norm_target = normalize_driver_name(driver_name).lower()
    today_dt = date.today()
    start_cutoff_dt = today_dt - timedelta(days=max(1, int(window_days) - 1))

    by_date: Dict[str, Dict[str, Any]] = {}
    for source_lbl, b_res, is_live in all_blocks:
        wk_of = b_res.cycle_dates.week1_start.isoformat()
        for day_idx, wk_num, day_label, iso_date in b_res.cycle_dates.day_labels:
            try:
                cur_dt = date.fromisoformat(iso_date[:10])
            except Exception:
                continue
            if cur_dt < start_cutoff_dt and not is_live:
                continue

            for (t_k, v_k, s_k), raw_occ in b_res.grid_lookup.items():
                if t_k != day_idx:
                    continue
                occ_str = str(raw_occ or "").strip()
                if not occ_str or occ_str == "GROUNDED" or _is_open_or_unassigned_cell(occ_str):
                    continue
                if _is_called_out_cell(occ_str):
                    cell_drv = _extract_called_out_driver(occ_str)
                    status_tag = "🚨 Marked Called Out"
                else:
                    cell_drv = normalize_driver_name(occ_str)
                    status_tag = "🟢 Scheduled"

                if cell_drv.lower() == norm_target:
                    iso_clean = iso_date[:10]
                    by_date.setdefault(
                        iso_clean,
                        {
                            "calendar_date": iso_clean,
                            "day_idx": int(day_idx),
                            "day_label": day_label,
                            "week_of": wk_of,
                            "vehicle": str(v_k),
                            "shift_key": str(s_k),
                            "base_shift": normalize_raw_shift(s_k),
                            "source_label": source_lbl,
                            "is_live": bool(is_live),
                            "status_tag": status_tag,
                            "block_res": b_res,
                        },
                    )
    return sorted(by_date.values(), key=lambda x: x["calendar_date"], reverse=True)


def _compute_rolling_callout_metrics(
    window_days: int = 60,
    include_future_cycle_days: bool = False,
) -> Dict[str, Any]:
    """Computes rolling 60-day statistics for both Call-Outs and Tardiness."""
    today_dt = date.today()
    start_cutoff_dt = today_dt - timedelta(days=max(1, int(window_days) - 1))

    all_blocks = _collect_all_schedule_blocks_for_analytics()
    primary_res: ScheduleResult = st.session_state.schedule_result

    max_published_dt = max(
        (b_res.cycle_dates.week2_end for _, b_res, is_live in all_blocks if is_live),
        default=today_dt,
    )
    end_cutoff_dt = max(today_dt, max_published_dt) if include_future_cycle_days else today_dt

    db_callouts: List[CallOutRecordResponse] = run_async(_execute_list_call_out_records())
    db_tardies: List[Dict[str, Any]] = run_async(_db_list_tardiness_records())

    scheduled_by_driver_date: Dict[Tuple[str, str], Dict[str, str]] = {}
    callout_by_driver_date: Dict[Tuple[str, str], Dict[str, Any]] = {}
    tardy_by_driver_date: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for source_lbl, b_res, _ in all_blocks:
        for day_idx, wk_num, day_label, iso_date in b_res.cycle_dates.day_labels:
            try:
                cur_dt = date.fromisoformat(iso_date[:10])
            except Exception:
                continue
            if not (start_cutoff_dt <= cur_dt <= end_cutoff_dt):
                continue

            for (t_k, v_k, s_k), raw_occ in b_res.grid_lookup.items():
                if t_k != day_idx:
                    continue
                occ_str = str(raw_occ or "").strip()
                if not occ_str or occ_str == "GROUNDED" or _is_open_or_unassigned_cell(occ_str):
                    continue

                base_shf = normalize_raw_shift(s_k)
                if _is_called_out_cell(occ_str):
                    co_drv = _extract_called_out_driver(occ_str)
                    if co_drv:
                        key = (iso_date[:10], co_drv)
                        scheduled_by_driver_date.setdefault(
                            key,
                            {
                                "calendar_date": iso_date[:10],
                                "day_label": day_label,
                                "driver": co_drv,
                                "vehicle": v_k,
                                "shift": base_shf,
                                "shift_key": s_k,
                                "source": source_lbl,
                            },
                        )
                        callout_by_driver_date.setdefault(
                            key,
                            {
                                "id": None,
                                "incident_type": "Call-Out",
                                "calendar_date": iso_date[:10],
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
                        key = (iso_date[:10], norm_drv)
                        scheduled_by_driver_date.setdefault(
                            key,
                            {
                                "calendar_date": iso_date[:10],
                                "day_label": day_label,
                                "driver": norm_drv,
                                "vehicle": v_k,
                                "shift": base_shf,
                                "shift_key": s_k,
                                "source": source_lbl,
                            },
                        )

    for co_rec in db_callouts:
        try:
            co_dt = date.fromisoformat(co_rec.calendarDate[:10])
        except Exception:
            continue
        if not (start_cutoff_dt <= co_dt <= end_cutoff_dt):
            continue

        norm_drv = normalize_driver_name(co_rec.driver)
        key = (co_rec.calendarDate[:10], norm_drv)
        base_shf = normalize_raw_shift(co_rec.shift)

        scheduled_by_driver_date[key] = {
            "calendar_date": co_rec.calendarDate[:10],
            "day_label": co_rec.dayLabel,
            "driver": norm_drv,
            "vehicle": co_rec.vehicle,
            "shift": base_shf,
            "shift_key": co_rec.shift,
            "source": f"Cycle {co_rec.weekOf}",
        }
        callout_by_driver_date[key] = {
            "id": co_rec.id,
            "incident_type": "Call-Out",
            "calendar_date": co_rec.calendarDate[:10],
            "day_label": co_rec.dayLabel,
            "week_of": co_rec.weekOf,
            "day_idx": co_rec.dayIdx,
            "driver": norm_drv,
            "vehicle": co_rec.vehicle,
            "shift": base_shf,
            "shift_key": co_rec.shift,
            "SlotAction": (
                "Vacated to OPEN SHIFT" if co_rec.vacatedToOpen else "Kept Marked as Called Out"
            ),
            "notes": co_rec.notes or "",
            "created_at": co_rec.createdAt,
        }

    for td_rec in db_tardies:
        try:
            td_dt = date.fromisoformat(str(td_rec["calendarDate"])[:10])
        except Exception:
            continue
        if not (start_cutoff_dt <= td_dt <= end_cutoff_dt):
            continue

        norm_drv = normalize_driver_name(str(td_rec["driver"]))
        cal_iso = str(td_rec["calendarDate"])[:10]
        key = (cal_iso, norm_drv)
        base_shf = normalize_raw_shift(str(td_rec["shift"]))

        scheduled_by_driver_date.setdefault(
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
        tardy_by_driver_date[key] = {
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

    driver_rows: List[Dict[str, Any]] = []
    fleet_scheduled = 0
    fleet_callouts = 0
    fleet_tardies = 0
    morning_scheduled = 0
    morning_callouts = 0
    morning_tardies = 0
    afternoon_scheduled = 0
    afternoon_callouts = 0
    afternoon_tardies = 0

    for d_prof in primary_res.driver_profiles:
        d_name = d_prof.name
        d_sched_items = [
            v for (dt_str, drv), v in scheduled_by_driver_date.items() if drv.lower() == d_name.lower()
        ]
        d_co_items = [
            v for (dt_str, drv), v in callout_by_driver_date.items() if drv.lower() == d_name.lower()
        ]
        d_td_items = [
            v for (dt_str, drv), v in tardy_by_driver_date.items() if drv.lower() == d_name.lower()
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
        if d_prof.shift_type == "Morning":
            morning_scheduled += sched_cnt
            morning_callouts += co_cnt
            morning_tardies += td_cnt
        else:
            afternoon_scheduled += sched_cnt
            afternoon_callouts += co_cnt
            afternoon_tardies += td_cnt

        co_dates_formatted = [
            f"{item['calendar_date']} ({item['day_label']} • Van {item['vehicle']}"
            + (f" — {item['notes']}" if item.get("notes") else "")
            + ")"
            for item in sorted(d_co_items, key=lambda x: x["calendar_date"], reverse=True)
        ]
        td_dates_formatted = [
            f"{item['calendar_date']} ({item['day_label']} • Van {item['vehicle']}"
            + (f" — {item['notes']}" if item.get("notes") else "")
            + ")"
            for item in sorted(d_td_items, key=lambda x: x["calendar_date"], reverse=True)
        ]

        driver_rows.append(
            {
                "Driver": d_name,
                "Shift Window": f"☀️ {d_prof.shift_type}" if d_prof.shift_type == "Morning" else f"🌇 {d_prof.shift_type}",
                "Scheduled Shifts": sched_cnt,
                "Shifts Worked": worked_cnt,
                "Call-Outs": co_cnt,
                "Call-Out %": round(co_pct, 1),
                "Tardies": td_cnt,
                "Tardy %": round(td_pct, 1),
                "Attendance Reliability %": round(rel_pct, 1),
                "On-Time %": round(ontime_pct, 1),
                "Call-Out Dates & Notes": ", ".join(co_dates_formatted) if co_dates_formatted else "— None",
                "Tardy Dates & Notes": ", ".join(td_dates_formatted) if td_dates_formatted else "— None",
            }
        )

    fleet_worked = max(0, fleet_scheduled - fleet_callouts)
    fleet_co_pct = (fleet_callouts / fleet_scheduled * 100.0) if fleet_scheduled > 0 else 0.0
    fleet_rel_pct = 100.0 - fleet_co_pct if fleet_scheduled > 0 else 100.0
    fleet_td_pct = (fleet_tardies / fleet_worked * 100.0) if fleet_worked > 0 else 0.0
    fleet_ontime_pct = max(0.0, 100.0 - fleet_td_pct) if fleet_worked > 0 else 100.0

    am_co_pct = (morning_callouts / morning_scheduled * 100.0) if morning_scheduled > 0 else 0.0
    pm_co_pct = (afternoon_callouts / afternoon_scheduled * 100.0) if afternoon_scheduled > 0 else 0.0

    all_callout_events = sorted(
        callout_by_driver_date.values(),
        key=lambda x: x["calendar_date"],
        reverse=True,
    )
    all_tardy_events = sorted(
        tardy_by_driver_date.values(),
        key=lambda x: x["calendar_date"],
        reverse=True,
    )
    combined_events = sorted(
        all_callout_events + all_tardy_events,
        key=lambda x: (x["calendar_date"], x["incident_type"]),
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
