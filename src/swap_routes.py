"""Driver Shift Swap & Open Shift Service Layer & Pydantic Schemas for Standalone Streamlit + Neon PostgreSQL."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
import logging
import re
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from src.database import (
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    CallOutRecordORM,
    CycleDateConfigORM,
    SwapRequest,
    VehicleSpecORM,
    get_db_session,
    init_db,
)

try:
    from src.database import DriverProfileORM, DriverUnavailableDayORM
except ImportError:
    DriverProfileORM = None  # type: ignore[assignment,misc]
    DriverUnavailableDayORM = None  # type: ignore[assignment,misc]

from src.email_service import send_status_notification_email
from src.guardrails import (
    _extract_pto_days_and_slots,
    _is_shift_giveaway_request,
    _is_time_off_request,
)
from src.models import (
    ALL_VEHICLES,
    DRIVER_EMAILS,
    DRIVER_NAME_ALIASES,
    GIVE_SHIFT_PARTNER_KEY,
    OPEN_SHIFT_LABEL,
    OPEN_SHIFTS_KEY,
    SEAT_1_SUFFIX,
    SEAT_2_SUFFIX,
    TIME_OFF_PARTNER_KEY,
    ScheduleResult,
    VehicleSpec,
    _extract_called_out_driver,
    _format_called_out_cell,
    _get_driver_exact_seat_key_on_day,
    _get_vehicle_crew_size,
    _is_called_out_cell,
    _is_open_or_unassigned_cell,
    _normalize_shift_preserving_seat,
    _parse_shift_and_seat,
    _shift_key_for_seat,
    generate_day_labels,
    is_open_shift_entity,
    is_synthetic_slot_status,
    normalize_driver_name,
    normalize_raw_shift,
)
from src.serialization import (
    _deserialize_schedule_result,
    _rebuild_assignments_and_lookups_from_grid,
    _serialize_schedule_result,
)
from src.state_persistence import (
    _load_json_meta_row,
    _persist_and_sync_state,
    _save_json_meta_row,
    _save_stacked_blocks_to_db,
)

logger = logging.getLogger(__name__)


# ==============================================================================
# 1. HELPER UTILITIES (TOKEN NORMALIZATION & VEHICLE/SHIFT RESOLUTION)
# ==============================================================================


def _is_pto_or_time_off_entity(name: Optional[str], notes: Optional[str] = "") -> bool:
    """Returns True if `name` or `notes` represents a Time-Off / PTO / Drop-Shift request."""
    if _is_time_off_request(name or "", notes or ""):
        return True
    s_up = str(name or "").strip().upper()
    return (
        s_up == TIME_OFF_PARTNER_KEY.upper()
        or "TIME OFF" in s_up
        or s_up in {"PTO", "DROP SHIFT", "UNAVAILABLE"}
    )


def _extract_vehicles_from_notes(notes: str) -> Tuple[str, str]:
    """
    Extracts `(driver1_vehicle, driver2_vehicle)` from auto-generated notes such as:
    - `'Open Shift Pickup: Alex claiming OPEN Van 745 on Thu 29th (Morning Shift)'`
    - `'Van 758 (Alex) ⇄ Van 731 (Jordan) • Dental appt'`
    """
    if not notes:
        return ("", "")
    vans = re.findall(r"Van\s+(\d{3,4})\b", notes, flags=re.IGNORECASE)
    if "open shift pickup" in notes.lower() and len(vans) >= 1:
        return ("", vans[0])
    if len(vans) >= 2:
        return (vans[0], vans[1])
    if len(vans) == 1:
        return (vans[0], "")
    return ("", "")


def _resolve_single_day_idx_from_text(
    day_text: Optional[str],
    day_labels: Optional[List[Tuple[int, int, str, str]]] = None,
    block_res: Optional[ScheduleResult] = None,
) -> Optional[int]:
    """
    Resolves a 0..13 day index from human-readable day strings such as
    `'Thu 29th (W1)'`, `'Sun 1st (W2)'`, or `'Day 4'` when `driver1DayIdx` / `driver2DayIdx` is None.
    """
    if not day_text:
        return None
    raw = str(day_text).strip()
    if not raw:
        return None

    m_day_num = re.search(r"\bDay\s*(\d{1,2})\b", raw, flags=re.IGNORECASE)
    if m_day_num:
        val = int(m_day_num.group(1))
        if 0 <= val < 14:
            return val

    labels_source: List[Tuple[int, int, str, str]] = (
        list(block_res.cycle_dates.day_labels)
        if (block_res is not None and block_res.cycle_dates is not None)
        else list(day_labels or [])
    )
    raw_low = raw.lower()
    for d_idx, wk_num, short_lbl, iso_dt in labels_source:
        short_low = str(short_lbl).strip().lower()
        if iso_dt and str(iso_dt).lower() in raw_low:
            return int(d_idx)
        if short_low and short_low in raw_low:
            if f"w{wk_num}" in raw_low or f"w{wk_num + 2}" in raw_low or "(" not in raw_low:
                return int(d_idx)
    for d_idx, _, short_lbl, _ in labels_source:
        short_low = str(short_lbl).strip().lower()
        if short_low and short_low in raw_low:
            return int(d_idx)
    return None


# ==============================================================================
# 2. PYDANTIC SCHEMAS FOR STREAMLIT SHIFT SWAP OPERATIONS
# ==============================================================================


class SwapRequestCreatePayload(BaseModel):
    """Payload for submitting a new shift swap, 1-way shift giveaway, or open shift pickup/swap."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: Optional[str] = None
    submittedAt: Optional[str] = None
    weekOf: str = Field(default="2026-10-25")
    driver1: str
    driver2: str
    driver1DayIdx: Optional[int] = None
    driver1Day: Optional[str] = None
    driver1Shift: str = Field(default="")
    driver1Vehicle: Optional[str] = ""
    driver2DayIdx: Optional[int] = None
    driver2Day: Optional[str] = None
    driver2Shift: str = Field(default="")
    driver2Vehicle: Optional[str] = ""
    openShiftRequestMode: Literal["pickup", "swap", "giveaway"] = Field(default="swap")
    notes: str = Field(default="")
    status: Literal["Pending", "Approved", "Declined"] = Field(default="Pending")

    @model_validator(mode="after")
    def validate_open_shift_mode_and_indices(self) -> "SwapRequestCreatePayload":
        d1_clean = self.driver1.strip()
        d2_clean = self.driver2.strip()
        if not d1_clean or not d2_clean:
            raise ValueError("Both driver1 and driver2 (or OPEN SHIFTS) are required.")
        if d1_clean.lower() == d2_clean.lower():
            raise ValueError("driver1 and driver2 cannot be identical.")

        has_open_partner = is_open_shift_entity(d1_clean) or is_open_shift_entity(d2_clean)

        if (
            has_open_partner
            and self.driver1DayIdx is None
            and self.driver2DayIdx is not None
            and is_open_shift_entity(d2_clean)
        ):
            self.openShiftRequestMode = "pickup"
        elif (
            has_open_partner
            and self.driver2DayIdx is None
            and self.driver1DayIdx is not None
            and is_open_shift_entity(d1_clean)
        ):
            self.driver1, self.driver2 = d2_clean, OPEN_SHIFTS_KEY
            self.driver2DayIdx = self.driver1DayIdx
            self.driver2Day = self.driver1Day
            self.driver2Shift = self.driver1Shift
            self.driver2Vehicle = self.driver1Vehicle
            self.driver1DayIdx = None
            self.driver1Day = "Pick Up Only (No Shift Given Up)"
            self.driver1Shift = "Extra Shift Pickup"
            self.driver1Vehicle = ""
            self.openShiftRequestMode = "pickup"
        elif (
            not has_open_partner
            and not _is_pto_or_time_off_entity(d2_clean)
            and self.driver1DayIdx is not None
            and self.driver2DayIdx is None
        ):
            self.openShiftRequestMode = "giveaway"

        if self.openShiftRequestMode == "pickup":
            if not has_open_partner:
                raise ValueError(
                    "openShiftRequestMode='pickup' requires one side to be 'OPEN SHIFTS'."
                )
            if is_open_shift_entity(self.driver1) and not is_open_shift_entity(self.driver2):
                self.driver1, self.driver2 = self.driver2, OPEN_SHIFTS_KEY
                self.driver2DayIdx = self.driver1DayIdx
                self.driver2Day = self.driver1Day
                self.driver2Shift = self.driver1Shift
                self.driver2Vehicle = self.driver1Vehicle
            self.driver2 = OPEN_SHIFTS_KEY
            self.driver1DayIdx = None
            if not self.driver1Day:
                self.driver1Day = "Pick Up Only (No Shift Given Up)"
            if not self.driver1Shift:
                self.driver1Shift = "Extra Shift Pickup"
            self.driver1Vehicle = ""

            if self.driver2DayIdx is None or not (0 <= int(self.driver2DayIdx) < 14):
                raise ValueError(
                    "openShiftRequestMode='pickup' requires a valid driver2DayIdx (0..13) for the open shift."
                )
        elif self.openShiftRequestMode == "giveaway":
            if has_open_partner or _is_pto_or_time_off_entity(d2_clean):
                raise ValueError(
                    "openShiftRequestMode='giveaway' requires two distinct drivers (driver1 giving shift to driver2)."
                )
            if self.driver1DayIdx is None or not (0 <= int(self.driver1DayIdx) < 14):
                raise ValueError(
                    "openShiftRequestMode='giveaway' requires a valid driver1DayIdx (0..13) for the shift being given away."
                )
            self.driver2DayIdx = None
            if not self.driver2Day:
                self.driver2Day = (
                    f"Covers {self.driver1Day}"
                    if self.driver1Day
                    else "Covering Shift (No Shift Traded)"
                )
            if not self.driver2Shift:
                self.driver2Shift = (
                    f"Take Over {self.driver1Shift}"
                    if self.driver1Shift
                    else "Take Over Shift (1-Way Giveaway)"
                )
            if not self.driver2Vehicle and self.driver1Vehicle:
                self.driver2Vehicle = self.driver1Vehicle
        else:
            if self.driver1DayIdx is None or self.driver2DayIdx is None:
                raise ValueError(
                    "openShiftRequestMode='swap' requires both driver1DayIdx and driver2DayIdx (0..13)."
                )
            if not (0 <= int(self.driver1DayIdx) < 14) or not (0 <= int(self.driver2DayIdx) < 14):
                raise ValueError("driver1DayIdx and driver2DayIdx must be between 0 and 13.")

        return self


class SwapStatusUpdatePayload(BaseModel):
    """Payload for updating a swap request's approval status."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    status: Literal["Pending", "Approved", "Declined"]
    request: Optional[SwapRequestCreatePayload] = None


class SwapRequestResponse(BaseModel):
    """Serialized `SwapRequest` representation returned to the Streamlit UI."""

    id: str
    submittedAt: str
    weekOf: str
    driver1: str
    driver1Day: str
    driver1DayIdx: Optional[int]
    driver1Shift: str
    driver1Vehicle: str
    driver2: str
    driver2Day: str
    driver2DayIdx: Optional[int]
    driver2Shift: str
    driver2Vehicle: str
    openShiftRequestMode: str
    notes: str
    status: str


class SwapMutationResult(BaseModel):
    """Result schema matching `submitSwapRequestToSheet` and `updateSwapStatusInSheet`."""

    success: bool
    id: str
    status: str
    scheduleUpdated: bool = False
    emailSent: bool = False
    recipients: List[str] = Field(default_factory=list)
    emailError: Optional[str] = None
    request: SwapRequestResponse

    @property
    def openShiftRequestMode(self) -> str:
        return self.request.openShiftRequestMode

    @property
    def notes(self) -> str:
        return self.request.notes


# ==============================================================================
# 3. CORE SCHEDULE MUTATION LOGIC (`applySwapToSchedule` & `revertSwapFromSchedule`)
# ==============================================================================


async def _resolve_cycle_day_metadata(
    session: AsyncSession,
) -> List[Tuple[int, int, str, str]]:
    """Loads `(day_idx, week_num, short_label, iso_date)` from `CycleDateConfigORM`."""
    cd_orm = await session.get(CycleDateConfigORM, 1)
    start_dt = cd_orm.week1_start if cd_orm is not None else date(2026, 10, 25)
    length = int(cd_orm.cycle_length_days) if cd_orm is not None else 14
    return generate_day_labels(start_dt, length)


async def _resolve_slot_vehicle(
    session: AsyncSession,
    day_idx: int,
    raw_shift: str,
    entity_name: str,
    explicit_vehicle: str,
    meta_orm: Optional[ActiveScheduleMetadataORM],
) -> str:
    """Determines the target `vehicle_id` for `(day_idx, raw_shift)`."""
    if explicit_vehicle and explicit_vehicle.strip():
        return explicit_vehicle.strip()

    if not is_open_shift_entity(entity_name) and not _is_pto_or_time_off_entity(entity_name):
        norm_drv = normalize_driver_name(entity_name)
        stmt = select(AssignmentRecordORM.vehicle).where(
            and_(
                AssignmentRecordORM.day_idx == day_idx,
                func.lower(AssignmentRecordORM.driver) == norm_drv.lower(),
            )
        )
        found_veh = (await session.execute(stmt)).scalars().first()
        if found_veh:
            return str(found_veh)

    v_rows = (
        await session.execute(
            select(VehicleSpecORM).order_by(VehicleSpecORM.display_order, VehicleSpecORM.vehicle_id)
        )
    ).scalars().all()
    assigned_vids = set(
        (
            await session.execute(
                select(AssignmentRecordORM.vehicle).where(
                    and_(
                        AssignmentRecordORM.day_idx == day_idx,
                        AssignmentRecordORM.shift == raw_shift,
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    for v_orm in v_rows:
        if v_orm.to_domain().is_active_on_day(day_idx) and v_orm.vehicle_id not in assigned_vids:
            return v_orm.vehicle_id

    if meta_orm and meta_orm.grid_lookup_serialized:
        for k_str, val in meta_orm.grid_lookup_serialized.items():
            parts = k_str.split("|")
            if len(parts) == 3 and int(parts[0]) == day_idx and parts[2] == raw_shift:
                if is_open_shift_entity(val):
                    return parts[1]

    return "731"


async def _resolve_slot_vehicle_and_shift_db(
    session: AsyncSession,
    day_idx: int,
    shift_label_str: Optional[str],
    entity_name: str,
    explicit_vehicle: str,
    grid_serialized: Dict[str, str],
    meta_orm: Optional[ActiveScheduleMetadataORM],
) -> Tuple[str, str]:
    """
    Resolves `(vehicle_id, exact_shift_key)` in PostgreSQL, preserving `'Morning'` vs
    `'Morning (Seat 2)'` on 2-person crew vehicles and matching existing `AssignmentRecordORM`
    rows for assigned drivers.
    """
    base_shf, explicit_seat = _parse_shift_and_seat(shift_label_str)
    has_explicit_seat = bool(
        re.search(r"seat\s*[12]", str(shift_label_str or ""), flags=re.IGNORECASE)
    )
    norm_shf_initial = _normalize_shift_preserving_seat(shift_label_str)

    # 1. If entity_name is an assigned driver, check their live AssignmentRecordORM row on day_idx
    if not is_open_shift_entity(entity_name) and not _is_pto_or_time_off_entity(entity_name):
        norm_drv = normalize_driver_name(entity_name)
        drv_rows = (
            await session.execute(
                select(AssignmentRecordORM).where(
                    and_(
                        AssignmentRecordORM.day_idx == day_idx,
                        func.lower(AssignmentRecordORM.driver) == norm_drv.lower(),
                    )
                )
            )
        ).scalars().all()
        if drv_rows:
            if explicit_vehicle and explicit_vehicle.strip():
                for r in drv_rows:
                    if str(r.vehicle).strip() == explicit_vehicle.strip():
                        return str(r.vehicle).strip(), _normalize_shift_preserving_seat(r.shift)
            return str(drv_rows[0].vehicle).strip(), _normalize_shift_preserving_seat(drv_rows[0].shift)

    veh_id = await _resolve_slot_vehicle(
        session, day_idx, norm_shf_initial, entity_name, explicit_vehicle, meta_orm
    )

    c_size = _get_vehicle_crew_size(veh_id)
    seat2_key = f"{base_shf}{SEAT_2_SUFFIX}"
    has_seat2_in_grid = f"{day_idx}|{veh_id}|{seat2_key}" in grid_serialized

    if c_size == 2 or has_seat2_in_grid:
        if has_explicit_seat:
            return veh_id, _shift_key_for_seat(base_shf, explicit_seat)
        if not is_open_shift_entity(entity_name) and not _is_pto_or_time_off_entity(entity_name):
            norm_d = normalize_driver_name(entity_name)
            occ2 = str(grid_serialized.get(f"{day_idx}|{veh_id}|{seat2_key}", "")).strip()
            if occ2.lower() == norm_d.lower():
                return veh_id, seat2_key
            return veh_id, base_shf
        else:
            occ1 = str(grid_serialized.get(f"{day_idx}|{veh_id}|{base_shf}", OPEN_SHIFT_LABEL)).strip()
            occ2 = str(grid_serialized.get(f"{day_idx}|{veh_id}|{seat2_key}", OPEN_SHIFT_LABEL)).strip()
            if not _is_open_or_unassigned_cell(occ1) and _is_open_or_unassigned_cell(occ2):
                return veh_id, seat2_key
            return veh_id, base_shf

    return veh_id, norm_shf_initial


async def _set_slot_occupant_in_db(
    session: AsyncSession,
    day_idx: int,
    vehicle_id: str,
    raw_shift: str,
    new_occupant: str,
    day_labels_map: Dict[int, Tuple[int, int, str, str]],
    grid_serialized: Dict[str, str],
) -> None:
    """
    Updates a single `(day_idx, vehicle_id, raw_shift)` slot in `assignment_records`
    and `grid_serialized`. Deletes the `AssignmentRecordORM` row whenever `new_occupant`
    is a synthetic status token so `assignment_records_driver_fkey` is never violated.
    """
    if not vehicle_id:
        return

    cell_key = f"{day_idx}|{vehicle_id}|{raw_shift}"
    existing_stmt = select(AssignmentRecordORM).where(
        and_(
            AssignmentRecordORM.day_idx == day_idx,
            AssignmentRecordORM.vehicle == vehicle_id,
            AssignmentRecordORM.shift == raw_shift,
        )
    )
    existing_orm = (await session.execute(existing_stmt)).scalars().first()

    occ_clean = str(new_occupant or "").strip()
    occ_upper = occ_clean.upper()

    if occ_upper == "GROUNDED":
        if existing_orm is not None:
            await session.delete(existing_orm)
        grid_serialized[cell_key] = "GROUNDED"
    elif (
        is_open_shift_entity(occ_clean)
        or _is_open_or_unassigned_cell(occ_clean)
        or _is_pto_or_time_off_entity(occ_clean)
        or is_synthetic_slot_status(occ_clean)
    ):
        if existing_orm is not None:
            await session.delete(existing_orm)
        if _is_called_out_cell(occ_clean):
            grid_serialized[cell_key] = occ_clean
        else:
            grid_serialized[cell_key] = OPEN_SHIFT_LABEL
    else:
        norm_driver = normalize_driver_name(occ_clean)
        # Ensure `norm_driver` does not have a conflicting duplicate assignment on `day_idx`
        dup_rows = (
            await session.execute(
                select(AssignmentRecordORM).where(
                    and_(
                        AssignmentRecordORM.day_idx == day_idx,
                        func.lower(AssignmentRecordORM.driver) == norm_driver.lower(),
                    )
                )
            )
        ).scalars().all()
        for dup in dup_rows:
            if dup.vehicle != vehicle_id or dup.shift != raw_shift:
                dup_key = f"{day_idx}|{dup.vehicle}|{dup.shift}"
                if str(grid_serialized.get(dup_key, "")).strip().lower() == norm_driver.lower():
                    grid_serialized[dup_key] = OPEN_SHIFT_LABEL
                await session.delete(dup)

        _, wk_num, short_lbl, iso_dt = day_labels_map.get(
            day_idx, (day_idx, (day_idx // 7) + 1, f"Day {day_idx}", "")
        )
        if existing_orm is not None:
            existing_orm.week_num = wk_num
            existing_orm.day_label = short_lbl
            existing_orm.calendar_date = iso_dt
            existing_orm.driver = norm_driver
        else:
            session.add(
                AssignmentRecordORM(
                    day_idx=day_idx,
                    week_num=wk_num,
                    day_label=short_lbl,
                    calendar_date=iso_dt,
                    vehicle=vehicle_id,
                    shift=raw_shift,
                    driver=norm_driver,
                )
            )
        grid_serialized[cell_key] = norm_driver


async def _rebuild_driver_lookup_serialized(
    session: AsyncSession,
    horizon: int = 14,
) -> Dict[str, List[str]]:
    """Recomputes `driver_lookup_serialized` from live `assignment_records` after a swap/pickup."""
    await session.flush()
    all_assignments = (
        await session.execute(
            select(AssignmentRecordORM).order_by(AssignmentRecordORM.day_idx)
        )
    ).scalars().all()

    driver_serialized: Dict[str, List[str]] = {}
    drivers_seen = {a.driver for a in all_assignments} | set(DRIVER_EMAILS.keys())
    for drv in drivers_seen:
        for t in range(horizon):
            driver_serialized[f"{drv}|{t}"] = ["OFF", "—"]

    for a in all_assignments:
        driver_serialized[f"{a.driver}|{int(a.day_idx)}"] = [a.shift, a.vehicle]

    return driver_serialized


async def _persist_active_schedule_metadata_in_db(
    session: AsyncSession,
    meta_orm: Optional[ActiveScheduleMetadataORM],
    grid_serialized: Dict[str, str],
    driver_serialized: Dict[str, List[str]],
) -> None:
    """Saves updated `grid_lookup_serialized` and `driver_lookup_serialized` onto `ActiveScheduleMetadataORM(id=1)`."""
    now_ts = datetime.now()
    if meta_orm is not None:
        meta_orm.grid_lookup_serialized = dict(grid_serialized)
        meta_orm.driver_lookup_serialized = dict(driver_serialized)
        meta_orm.saved_at = now_ts
        flag_modified(meta_orm, "grid_lookup_serialized")
        flag_modified(meta_orm, "driver_lookup_serialized")
        await session.execute(
            update(ActiveScheduleMetadataORM)
            .where(ActiveScheduleMetadataORM.id == 1)
            .values(
                grid_lookup_serialized=dict(grid_serialized),
                driver_lookup_serialized=dict(driver_serialized),
                saved_at=now_ts,
            )
        )
    else:
        session.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="UPDATED WITH APPROVED SHIFT SWAPS",
                objective_value=0.0,
                solve_time_seconds=0.0,
                grid_lookup_serialized=dict(grid_serialized),
                driver_lookup_serialized=dict(driver_serialized),
                saved_at=now_ts,
            )
        )


async def _update_driver_unavailable_days_in_db(
    session: AsyncSession,
    driver_name: str,
    pto_days: List[int],
    revert: bool = False,
) -> None:
    """Updates `DriverProfileORM.unavailable_day_rows` when a Time-Off (PTO) request is approved or reverted."""
    if DriverProfileORM is None or DriverUnavailableDayORM is None or not pto_days:
        return
    norm_drv = normalize_driver_name(driver_name)
    drv_orm = (
        await session.execute(
            select(DriverProfileORM)
            .options(selectinload(DriverProfileORM.unavailable_day_rows))
            .where(
                func.lower(DriverProfileORM.name) == norm_drv.lower()
            )
        )
    ).scalars().first()
    if drv_orm is None:
        return
    existing_rows_by_day: Dict[int, DriverUnavailableDayORM] = {
        int(row.day_idx): row
        for row in (drv_orm.unavailable_day_rows or [])
        if int(row.day_idx) >= 0
    }
    current_days = set(existing_rows_by_day.keys())
    target_pto_days = {int(d) for d in pto_days if int(d) >= 0}
    if not revert:
        updated_days = sorted(current_days | target_pto_days)
    else:
        updated_days = sorted(current_days - target_pto_days)
    drv_orm.unavailable_day_rows = [
        existing_rows_by_day[d_idx]
        if d_idx in existing_rows_by_day
        else DriverUnavailableDayORM(driver_name=drv_orm.name, day_idx=d_idx)
        for d_idx in updated_days
    ]
    if hasattr(session, "flush"):
        await session.flush()


async def apply_swap_to_schedule_db(
    session: AsyncSession,
    swap_req: SwapRequest,
) -> bool:
    """Applies a swap, open-shift pickup, or Time-Off (PTO) request directly to the database assignment records."""
    day_labels = await _resolve_cycle_day_metadata(session)
    day_labels_map = {d[0]: d for d in day_labels}
    meta_orm = await session.get(ActiveScheduleMetadataORM, 1)
    grid_serialized: Dict[str, str] = (
        dict(meta_orm.grid_lookup_serialized)
        if (meta_orm and meta_orm.grid_lookup_serialized)
        else {}
    )
    # Ensure grid_serialized reflects all current AssignmentRecordORM rows prior to mutation
    live_rows = (await session.execute(select(AssignmentRecordORM))).scalars().all()
    for r in live_rows:
        grid_serialized[f"{int(r.day_idx)}|{r.vehicle}|{r.shift}"] = r.driver

    # 1. Intercept Time-Off / PTO / Drop-Shift requests (`driver2 == "TIME OFF (PTO)"`)
    if _is_pto_or_time_off_entity(swap_req.driver2, swap_req.notes) or _is_pto_or_time_off_entity(
        swap_req.driver1, swap_req.notes
    ):
        pto_days, vacated_map = _extract_pto_days_and_slots(swap_req)
        if not pto_days:
            fallback_d1 = (
                int(swap_req.driver1DayIdx)
                if swap_req.driver1DayIdx is not None
                else _resolve_single_day_idx_from_text(swap_req.driver1Day, day_labels=day_labels)
            )
            fallback_d2 = (
                int(swap_req.driver2DayIdx)
                if swap_req.driver2DayIdx is not None
                else _resolve_single_day_idx_from_text(swap_req.driver2Day, day_labels=day_labels)
            )
            pto_days = sorted(
                {
                    int(idx)
                    for idx in (fallback_d1, fallback_d2)
                    if idx is not None and 0 <= int(idx) < 14
                }
            )
        target_drv_raw = (
            swap_req.driver2
            if _is_pto_or_time_off_entity(swap_req.driver1)
            else swap_req.driver1
        )
        norm_d1 = normalize_driver_name(target_drv_raw)

        for d_idx in pto_days:
            if d_idx in vacated_map:
                shf_v, veh_v = vacated_map[d_idx]
                await _set_slot_occupant_in_db(
                    session=session,
                    day_idx=int(d_idx),
                    vehicle_id=veh_v,
                    raw_shift=_normalize_shift_preserving_seat(shf_v),
                    new_occupant=OPEN_SHIFTS_KEY,
                    day_labels_map=day_labels_map,
                    grid_serialized=grid_serialized,
                )

            # Delete ALL AssignmentRecordORM rows for `norm_d1` on `d_idx` (Morning, Afternoon, Seat 1 & Seat 2)
            drv_rows = (
                await session.execute(
                    select(AssignmentRecordORM).where(
                        and_(
                            AssignmentRecordORM.day_idx == int(d_idx),
                            func.lower(AssignmentRecordORM.driver) == norm_d1.lower(),
                        )
                    )
                )
            ).scalars().all()
            for r_orm in drv_rows:
                grid_serialized[f"{int(d_idx)}|{r_orm.vehicle}|{r_orm.shift}"] = OPEN_SHIFT_LABEL
                await session.delete(r_orm)

            # Also clear any matching cells in `grid_serialized` on `d_idx`
            for k_str, occ_val in list(grid_serialized.items()):
                parts = str(k_str).split("|")
                if (
                    len(parts) == 3
                    and parts[0].strip().lstrip("-").isdigit()
                    and int(parts[0]) == int(d_idx)
                    and str(occ_val).strip().lower() == norm_d1.lower()
                ):
                    grid_serialized[k_str] = OPEN_SHIFT_LABEL

        await _update_driver_unavailable_days_in_db(
            session, norm_d1, pto_days, revert=False
        )
        driver_serialized = await _rebuild_driver_lookup_serialized(
            session, horizon=len(day_labels)
        )
        await _persist_active_schedule_metadata_in_db(
            session, meta_orm, grid_serialized, driver_serialized
        )
        return True

    note_v1, note_v2 = _extract_vehicles_from_notes(swap_req.notes or "")
    d1_veh = (swap_req.driver1Vehicle or note_v1 or "").strip()
    d2_veh = (swap_req.driver2Vehicle or note_v2 or "").strip()

    resolved_d1_idx = (
        int(swap_req.driver1DayIdx)
        if swap_req.driver1DayIdx is not None
        else _resolve_single_day_idx_from_text(swap_req.driver1Day, day_labels=day_labels)
    )
    resolved_d2_idx = (
        int(swap_req.driver2DayIdx)
        if swap_req.driver2DayIdx is not None
        else _resolve_single_day_idx_from_text(swap_req.driver2Day, day_labels=day_labels)
    )

    is_pickup_mode = (
        swap_req.openShiftRequestMode == "pickup"
        or (
            resolved_d1_idx is None
            and is_open_shift_entity(swap_req.driver2)
            and resolved_d2_idx is not None
        )
    )
    is_giveaway_mode = _is_shift_giveaway_request(swap_req)

    if is_giveaway_mode and resolved_d1_idx is not None:
        day1 = int(resolved_d1_idx)
        swap_req.driver1DayIdx = day1
        resolved_v1, d1_exact_shift = await _resolve_slot_vehicle_and_shift_db(
            session,
            day1,
            swap_req.driver1Shift,
            swap_req.driver1,
            d1_veh or d2_veh,
            grid_serialized,
            meta_orm,
        )
        swap_req.driver1Vehicle = resolved_v1
        swap_req.driver2Vehicle = resolved_v1
        await _set_slot_occupant_in_db(
            session=session,
            day_idx=day1,
            vehicle_id=resolved_v1,
            raw_shift=d1_exact_shift,
            new_occupant=swap_req.driver2,
            day_labels_map=day_labels_map,
            grid_serialized=grid_serialized,
        )
    elif is_pickup_mode and resolved_d2_idx is not None:
        target_day = int(resolved_d2_idx)
        swap_req.driver2DayIdx = target_day
        resolved_v2, d2_exact_shift = await _resolve_slot_vehicle_and_shift_db(
            session,
            target_day,
            swap_req.driver2Shift,
            swap_req.driver2,
            d2_veh,
            grid_serialized,
            meta_orm,
        )
        swap_req.driver2Vehicle = resolved_v2
        await _set_slot_occupant_in_db(
            session=session,
            day_idx=target_day,
            vehicle_id=resolved_v2,
            raw_shift=d2_exact_shift,
            new_occupant=swap_req.driver1,
            day_labels_map=day_labels_map,
            grid_serialized=grid_serialized,
        )
    elif resolved_d1_idx is not None and resolved_d2_idx is not None:
        day1 = int(resolved_d1_idx)
        day2 = int(resolved_d2_idx)
        swap_req.driver1DayIdx = day1
        swap_req.driver2DayIdx = day2

        resolved_v1, d1_exact_shift = await _resolve_slot_vehicle_and_shift_db(
            session,
            day1,
            swap_req.driver1Shift,
            swap_req.driver1,
            d1_veh,
            grid_serialized,
            meta_orm,
        )
        resolved_v2, d2_exact_shift = await _resolve_slot_vehicle_and_shift_db(
            session,
            day2,
            swap_req.driver2Shift,
            swap_req.driver2,
            d2_veh,
            grid_serialized,
            meta_orm,
        )
        swap_req.driver1Vehicle = resolved_v1
        swap_req.driver2Vehicle = resolved_v2

        new_occupant_slot1 = (
            OPEN_SHIFTS_KEY if is_open_shift_entity(swap_req.driver2) else swap_req.driver2
        )
        new_occupant_slot2 = (
            OPEN_SHIFTS_KEY if is_open_shift_entity(swap_req.driver1) else swap_req.driver1
        )

        await _set_slot_occupant_in_db(
            session=session,
            day_idx=day1,
            vehicle_id=resolved_v1,
            raw_shift=d1_exact_shift,
            new_occupant=new_occupant_slot1,
            day_labels_map=day_labels_map,
            grid_serialized=grid_serialized,
        )
        if not _is_pto_or_time_off_entity(swap_req.driver2):
            await _set_slot_occupant_in_db(
                session=session,
                day_idx=day2,
                vehicle_id=resolved_v2,
                raw_shift=d2_exact_shift,
                new_occupant=new_occupant_slot2,
                day_labels_map=day_labels_map,
                grid_serialized=grid_serialized,
            )
    else:
        return False

    driver_serialized = await _rebuild_driver_lookup_serialized(
        session, horizon=len(day_labels)
    )
    await _persist_active_schedule_metadata_in_db(
        session, meta_orm, grid_serialized, driver_serialized
    )
    return True


async def revert_swap_from_schedule_db(
    session: AsyncSession,
    swap_req: SwapRequest,
) -> bool:
    """Reverses a previously approved swap, 1-way shift giveaway, open-shift pickup, or Time-Off (PTO) request."""
    day_labels = await _resolve_cycle_day_metadata(session)
    day_labels_map = {d[0]: d for d in day_labels}
    meta_orm = await session.get(ActiveScheduleMetadataORM, 1)
    grid_serialized: Dict[str, str] = (
        dict(meta_orm.grid_lookup_serialized)
        if (meta_orm and meta_orm.grid_lookup_serialized)
        else {}
    )
    live_rows = (await session.execute(select(AssignmentRecordORM))).scalars().all()
    for r in live_rows:
        grid_serialized[f"{int(r.day_idx)}|{r.vehicle}|{r.shift}"] = r.driver

    if _is_pto_or_time_off_entity(swap_req.driver2, swap_req.notes) or _is_pto_or_time_off_entity(
        swap_req.driver1, swap_req.notes
    ):
        pto_days, vacated_map = _extract_pto_days_and_slots(swap_req)
        if not pto_days:
            fallback_d1 = (
                int(swap_req.driver1DayIdx)
                if swap_req.driver1DayIdx is not None
                else _resolve_single_day_idx_from_text(swap_req.driver1Day, day_labels=day_labels)
            )
            fallback_d2 = (
                int(swap_req.driver2DayIdx)
                if swap_req.driver2DayIdx is not None
                else _resolve_single_day_idx_from_text(swap_req.driver2Day, day_labels=day_labels)
            )
            pto_days = sorted(
                {
                    int(idx)
                    for idx in (fallback_d1, fallback_d2)
                    if idx is not None and 0 <= int(idx) < 14
                }
            )
        target_drv_raw = (
            swap_req.driver2
            if _is_pto_or_time_off_entity(swap_req.driver1)
            else swap_req.driver1
        )
        norm_d1 = normalize_driver_name(target_drv_raw)
        for d_idx in pto_days:
            if d_idx in vacated_map:
                shf_v, veh_v = vacated_map[d_idx]
                norm_shf_v = _normalize_shift_preserving_seat(shf_v)
                cell_key = f"{int(d_idx)}|{veh_v}|{norm_shf_v}"
                cur_occ = grid_serialized.get(cell_key, OPEN_SHIFT_LABEL)
                if is_open_shift_entity(cur_occ) or _is_open_or_unassigned_cell(cur_occ):
                    await _set_slot_occupant_in_db(
                        session=session,
                        day_idx=int(d_idx),
                        vehicle_id=veh_v,
                        raw_shift=norm_shf_v,
                        new_occupant=norm_d1,
                        day_labels_map=day_labels_map,
                        grid_serialized=grid_serialized,
                    )

        await _update_driver_unavailable_days_in_db(
            session, norm_d1, pto_days, revert=True
        )
        driver_serialized = await _rebuild_driver_lookup_serialized(
            session, horizon=len(day_labels)
        )
        await _persist_active_schedule_metadata_in_db(
            session, meta_orm, grid_serialized, driver_serialized
        )
        return True

    note_v1, note_v2 = _extract_vehicles_from_notes(swap_req.notes or "")
    d1_veh = (swap_req.driver1Vehicle or note_v1 or "").strip()
    d2_veh = (swap_req.driver2Vehicle or note_v2 or "").strip()

    resolved_d1_idx = (
        int(swap_req.driver1DayIdx)
        if swap_req.driver1DayIdx is not None
        else _resolve_single_day_idx_from_text(swap_req.driver1Day, day_labels=day_labels)
    )
    resolved_d2_idx = (
        int(swap_req.driver2DayIdx)
        if swap_req.driver2DayIdx is not None
        else _resolve_single_day_idx_from_text(swap_req.driver2Day, day_labels=day_labels)
    )

    is_pickup_mode = (
        swap_req.openShiftRequestMode == "pickup"
        or (
            resolved_d1_idx is None
            and is_open_shift_entity(swap_req.driver2)
            and resolved_d2_idx is not None
        )
    )
    is_giveaway_mode = _is_shift_giveaway_request(swap_req)

    if is_giveaway_mode and resolved_d1_idx is not None:
        day1 = int(resolved_d1_idx)
        resolved_v1, d1_exact_shift = await _resolve_slot_vehicle_and_shift_db(
            session,
            day1,
            swap_req.driver1Shift,
            swap_req.driver2,
            d1_veh or d2_veh,
            grid_serialized,
            meta_orm,
        )
        await _set_slot_occupant_in_db(
            session=session,
            day_idx=day1,
            vehicle_id=resolved_v1,
            raw_shift=d1_exact_shift,
            new_occupant=swap_req.driver1,
            day_labels_map=day_labels_map,
            grid_serialized=grid_serialized,
        )
    elif is_pickup_mode and resolved_d2_idx is not None:
        target_day = int(resolved_d2_idx)
        resolved_v2, d2_exact_shift = await _resolve_slot_vehicle_and_shift_db(
            session,
            target_day,
            swap_req.driver2Shift,
            swap_req.driver1,
            d2_veh,
            grid_serialized,
            meta_orm,
        )
        await _set_slot_occupant_in_db(
            session=session,
            day_idx=target_day,
            vehicle_id=resolved_v2,
            raw_shift=d2_exact_shift,
            new_occupant=OPEN_SHIFTS_KEY,
            day_labels_map=day_labels_map,
            grid_serialized=grid_serialized,
        )
    elif resolved_d1_idx is not None and resolved_d2_idx is not None:
        day1 = int(resolved_d1_idx)
        day2 = int(resolved_d2_idx)
        resolved_v1, d1_exact_shift = await _resolve_slot_vehicle_and_shift_db(
            session,
            day1,
            swap_req.driver1Shift,
            swap_req.driver2,
            d1_veh,
            grid_serialized,
            meta_orm,
        )
        resolved_v2, d2_exact_shift = await _resolve_slot_vehicle_and_shift_db(
            session,
            day2,
            swap_req.driver2Shift,
            swap_req.driver1,
            d2_veh,
            grid_serialized,
            meta_orm,
        )

        orig_slot1 = (
            OPEN_SHIFTS_KEY if is_open_shift_entity(swap_req.driver1) else swap_req.driver1
        )
        orig_slot2 = (
            OPEN_SHIFTS_KEY if is_open_shift_entity(swap_req.driver2) else swap_req.driver2
        )

        await _set_slot_occupant_in_db(
            session=session,
            day_idx=day1,
            vehicle_id=resolved_v1,
            raw_shift=d1_exact_shift,
            new_occupant=orig_slot1,
            day_labels_map=day_labels_map,
            grid_serialized=grid_serialized,
        )
        if not _is_pto_or_time_off_entity(swap_req.driver2):
            await _set_slot_occupant_in_db(
                session=session,
                day_idx=day2,
                vehicle_id=resolved_v2,
                raw_shift=d2_exact_shift,
                new_occupant=orig_slot2,
                day_labels_map=day_labels_map,
                grid_serialized=grid_serialized,
            )
    else:
        return False

    driver_serialized = await _rebuild_driver_lookup_serialized(
        session, horizon=len(day_labels)
    )
    await _persist_active_schedule_metadata_in_db(
        session, meta_orm, grid_serialized, driver_serialized
    )
    return True


# ==============================================================================
# 4. ASYNCHRONOUS DATABASE CRUD FUNCTIONS
# ==============================================================================


async def _generate_next_swap_id(
    session: AsyncSession,
    preferred_id: Optional[str] = None,
    exclude_ids: Optional[set[str]] = None,
) -> str:
    """Generates collision-safe sequential swap IDs (`SWP-101`, `SWP-102`, ...)."""
    existing_ids = (await session.execute(select(SwapRequest.id))).scalars().all()
    pending_ids = [
        getattr(obj, "id", None)
        for obj in getattr(session, "new", ())
        if isinstance(obj, SwapRequest)
    ]
    taken_ids: set[str] = {
        str(raw_id).strip()
        for raw_id in (*existing_ids, *pending_ids, *(exclude_ids or set()))
        if raw_id is not None and str(raw_id).strip()
    }
    clean_pref = (preferred_id or "").strip()
    if clean_pref and clean_pref not in taken_ids:
        return clean_pref

    max_num = 100
    for raw_id in taken_ids:
        match = re.search(r"SWP-(\d+)", str(raw_id), flags=re.IGNORECASE)
        if match:
            max_num = max(max_num, int(match.group(1)))
    next_num = max_num + 1
    while f"SWP-{next_num}" in taken_ids:
        next_num += 1
    return f"SWP-{next_num}"


async def submit_swap_request_db(
    payload: SwapRequestCreatePayload,
    session: AsyncSession,
) -> SwapMutationResult:
    """Submits a new shift swap, 1-way shift giveaway, or open shift pickup/swap."""
    await init_db()

    req_id = await _generate_next_swap_id(session, preferred_id=payload.id)
    submitted_at = (payload.submittedAt or "").strip() or date.today().isoformat()

    day_labels = await _resolve_cycle_day_metadata(session)
    day_labels_map = {d[0]: f"{d[2]} (W{d[1]})" for d in day_labels}

    d1_norm = normalize_driver_name(payload.driver1)
    d2_norm = normalize_driver_name(payload.driver2)

    note_v1, note_v2 = _extract_vehicles_from_notes(payload.notes)
    d1_veh = (payload.driver1Vehicle or note_v1 or "").strip()
    d2_veh = (payload.driver2Vehicle or note_v2 or "").strip()

    db_open_mode = payload.openShiftRequestMode
    if payload.openShiftRequestMode == "pickup":
        d1_day_idx = None
        d1_day_str = payload.driver1Day or "Pick Up Only (No Shift Given Up)"
        d1_shift_str = payload.driver1Shift or "Extra Shift Pickup"
        d1_veh = ""

        d2_day_idx = int(payload.driver2DayIdx) if payload.driver2DayIdx is not None else 0
        d2_day_str = payload.driver2Day or day_labels_map.get(d2_day_idx, f"Day {d2_day_idx}")
        d2_shift_str = payload.driver2Shift or "Morning Shift"

        auto_note = (
            f"Open Shift Pickup: {d1_norm} claiming OPEN"
            f"{f' Van {d2_veh}' if d2_veh else ''} on {d2_day_str} ({d2_shift_str})"
        )
        notes_final = (
            payload.notes
            if "open shift pickup" in (payload.notes or "").lower()
            else (f"{auto_note} • {payload.notes}" if payload.notes else auto_note)
        )
    elif payload.openShiftRequestMode == "giveaway":
        d1_day_idx = int(payload.driver1DayIdx) if payload.driver1DayIdx is not None else 0
        d2_day_idx = None
        d1_day_str = payload.driver1Day or day_labels_map.get(d1_day_idx, f"Day {d1_day_idx}")
        d1_shift_str = payload.driver1Shift or "Morning Shift"
        d2_day_str = payload.driver2Day or f"Covers {d1_day_str}"
        d2_shift_str = payload.driver2Shift or f"Take Over {d1_shift_str}"
        d2_veh = d1_veh or d2_veh
        db_open_mode = "swap"

        auto_note = (
            f"Shift Giveaway: {d1_norm} giving"
            f"{f' Van {d1_veh}' if d1_veh else ''} on {d1_day_str} ({d1_shift_str}) to {d2_norm} [GIVEAWAY]"
        )
        if "[giveaway]" in (payload.notes or "").lower() or "shift giveaway:" in (payload.notes or "").lower():
            notes_final = payload.notes if "[giveaway]" in (payload.notes or "").lower() else f"{payload.notes} [GIVEAWAY]"
        else:
            notes_final = f"{auto_note} • {payload.notes}" if payload.notes else auto_note
    else:
        d1_day_idx = int(payload.driver1DayIdx) if payload.driver1DayIdx is not None else 0
        d2_day_idx = int(payload.driver2DayIdx) if payload.driver2DayIdx is not None else 0
        d1_day_str = payload.driver1Day or day_labels_map.get(d1_day_idx, f"Day {d1_day_idx}")
        d2_day_str = payload.driver2Day or day_labels_map.get(d2_day_idx, f"Day {d2_day_idx}")
        d1_shift_str = payload.driver1Shift or "Morning Shift"
        d2_shift_str = payload.driver2Shift or "Morning Shift"

        if d1_veh and d2_veh and "⇄" not in (payload.notes or ""):
            auto_note = f"Van {d1_veh} ({d1_norm}) ⇄ Van {d2_veh} ({d2_norm})"
            notes_final = f"{auto_note} • {payload.notes}" if payload.notes else auto_note
        else:
            notes_final = payload.notes or ""

    swap_orm = SwapRequest(
        id=req_id,
        submittedAt=submitted_at,
        weekOf=payload.weekOf,
        driver1=d1_norm,
        driver2=d2_norm,
        driver1DayIdx=d1_day_idx,
        driver1Day=d1_day_str,
        driver1Shift=d1_shift_str,
        driver1Vehicle=d1_veh,
        driver2DayIdx=d2_day_idx,
        driver2Day=d2_day_str,
        driver2Shift=d2_shift_str,
        driver2Vehicle=d2_veh,
        openShiftRequestMode=db_open_mode,
        notes=notes_final,
        status=payload.status,
    )

    attempted_ids: set[str] = set()
    schedule_updated = False
    for attempt in range(3):
        if attempt > 0:
            swap_orm.id = await _generate_next_swap_id(session, exclude_ids=attempted_ids)
        attempted_ids.add(swap_orm.id)
        session.add(swap_orm)
        schedule_updated = False
        if payload.status == "Approved":
            schedule_updated = await apply_swap_to_schedule_db(session, swap_orm)
        try:
            await session.commit()
            break
        except IntegrityError:
            await session.rollback()
            if attempt == 2:
                raise

    return SwapMutationResult(
        success=True,
        id=swap_orm.id,
        status=swap_orm.status,
        scheduleUpdated=schedule_updated,
        emailSent=False,
        recipients=[],
        emailError=None,
        request=SwapRequestResponse(**swap_orm.to_dict()),
    )


async def update_swap_status_db(
    request_id: str,
    payload: SwapStatusUpdatePayload,
    session: AsyncSession,
) -> SwapMutationResult:
    """Updates a swap request's approval status in the database."""
    await init_db()

    clean_id = request_id.strip()
    swap_orm = await session.get(SwapRequest, clean_id)
    prev_status = swap_orm.status if swap_orm is not None else "Pending"

    if swap_orm is None:
        if payload.request is None:
            raise LookupError(f"SwapRequest '{clean_id}' not found in database.")
        create_res = await submit_swap_request_db(
            payload.request.model_copy(update={"id": clean_id, "status": "Pending"}),
            session=session,
        )
        swap_orm = await session.get(SwapRequest, create_res.id)
        prev_status = "Pending"

    new_status = payload.status
    swap_orm.status = new_status
    swap_orm.updatedAt = datetime.now()

    schedule_updated = False
    if new_status == "Approved":
        # Run idempotently even if prev_status was already "Approved" so re-clicking Approve repairs stale rows
        schedule_updated = await apply_swap_to_schedule_db(session, swap_orm)
    elif prev_status == "Approved" and new_status != "Approved":
        schedule_updated = await revert_swap_from_schedule_db(session, swap_orm)

    await session.commit()
    await session.refresh(swap_orm)

    email_result = {"sent": False, "recipients": [], "error": None}
    if new_status in ("Approved", "Declined") and prev_status != new_status:
        email_result = send_status_notification_email(swap_orm, new_status)

    return SwapMutationResult(
        success=True,
        id=swap_orm.id,
        status=swap_orm.status,
        scheduleUpdated=schedule_updated,
        emailSent=bool(email_result["sent"]),
        recipients=list(email_result["recipients"]),
        emailError=email_result["error"],
        request=SwapRequestResponse(**swap_orm.to_dict()),
    )


async def list_swap_requests_db(
    session: AsyncSession,
    status_filter: Optional[str] = None,
    week_of: Optional[str] = None,
) -> List[SwapRequestResponse]:
    """Queries `swap_requests` in PostgreSQL."""
    await init_db()
    stmt = select(SwapRequest).order_by(SwapRequest.submitted_at.desc())
    if status_filter and status_filter.upper() != "ALL":
        stmt = stmt.where(SwapRequest.status == status_filter)
    if week_of:
        stmt = stmt.where(SwapRequest.weekOf == week_of)

    rows = (await session.execute(stmt)).scalars().all()
    return [SwapRequestResponse(**r.to_dict()) for r in rows]


# ==============================================================================
# 5. REFACTORED BLUEPRINT WRAPPERS & SESSION HELPERS
# ==============================================================================


async def _execute_swap_submit(payload: SwapRequestCreatePayload) -> SwapMutationResult:
    """Submits a new shift swap or open-shift pickup inside a managed `AsyncSession`."""
    async with get_db_session() as session:
        return await submit_swap_request_db(payload, session)


def _resolve_slot_veh_and_shift_key(
    grid_mut: Dict[Tuple[int, str, str], str],
    fleet: List[VehicleSpec],
    day_idx: int,
    shift_label_str: Optional[str],
    ent_name: str,
    explicit_v: str,
) -> Tuple[str, str]:
    """
    Resolves `(vehicle_id, exact_shift_key)` for a swap or open-shift pickup on `day_idx`,
    preserving `'Morning'` vs `'Morning (Seat 2)'`.
    """
    base_shf, explicit_seat = _parse_shift_and_seat(shift_label_str)
    has_explicit_seat = bool(re.search(r"seat\s*[12]", str(shift_label_str or ""), flags=re.IGNORECASE))

    veh_id = explicit_v.strip()
    if not veh_id:
        if not is_open_shift_entity(ent_name) and not _is_pto_or_time_off_entity(ent_name):
            norm_d = normalize_driver_name(ent_name)
            for (t, v, s), occ in grid_mut.items():
                if t == day_idx and normalize_raw_shift(s) == base_shf and occ.lower() == norm_d.lower():
                    return v, _normalize_shift_preserving_seat(s)
        for v_spec in fleet:
            if v_spec.is_active_on_day(day_idx):
                c_size = _get_vehicle_crew_size(v_spec)
                cand_keys = [base_shf, f"{base_shf}{SEAT_2_SUFFIX}"] if c_size == 2 else [base_shf]
                for ck in cand_keys:
                    occ = grid_mut.get((day_idx, v_spec.vehicle_id, ck), OPEN_SHIFT_LABEL)
                    if is_open_shift_entity(occ) or _is_open_or_unassigned_cell(occ):
                        return v_spec.vehicle_id, ck
        veh_id = "731"

    c_size = _get_vehicle_crew_size(veh_id)
    if c_size == 2 or (day_idx, veh_id, f"{base_shf}{SEAT_2_SUFFIX}") in grid_mut:
        if has_explicit_seat:
            return veh_id, _shift_key_for_seat(base_shf, explicit_seat)
        if not is_open_shift_entity(ent_name) and not _is_pto_or_time_off_entity(ent_name):
            norm_d = normalize_driver_name(ent_name)
            occ2 = str(grid_mut.get((day_idx, veh_id, f"{base_shf}{SEAT_2_SUFFIX}"), "")).strip()
            if occ2.lower() == norm_d.lower():
                return veh_id, f"{base_shf}{SEAT_2_SUFFIX}"
            return veh_id, base_shf
        else:
            occ1 = str(grid_mut.get((day_idx, veh_id, base_shf), OPEN_SHIFT_LABEL)).strip()
            occ2 = str(grid_mut.get((day_idx, veh_id, f"{base_shf}{SEAT_2_SUFFIX}"), OPEN_SHIFT_LABEL)).strip()
            if not _is_open_or_unassigned_cell(occ1) and _is_open_or_unassigned_cell(occ2):
                return veh_id, f"{base_shf}{SEAT_2_SUFFIX}"
            return veh_id, base_shf

    return veh_id, base_shf


def _apply_swap_or_revert_on_schedule_result(
    res: ScheduleResult,
    swap_req: SwapRequest,
    revert: bool = False,
) -> ScheduleResult:
    """Applies or reverts a `SwapRequest` directly on an in-memory `ScheduleResult`."""
    mut_res = deepcopy(res)
    grid_mut = dict(mut_res.grid_lookup)

    note_v1, note_v2 = _extract_vehicles_from_notes(swap_req.notes or "")
    d1_veh = (swap_req.driver1Vehicle or note_v1 or "").strip()
    d2_veh = (swap_req.driver2Vehicle or note_v2 or "").strip()

    if _is_pto_or_time_off_entity(swap_req.driver2, swap_req.notes) or _is_pto_or_time_off_entity(
        swap_req.driver1, swap_req.notes
    ):
        pto_days, vacated_map = _extract_pto_days_and_slots(swap_req)
        if not pto_days:
            fallback_d1 = (
                int(swap_req.driver1DayIdx)
                if swap_req.driver1DayIdx is not None
                else _resolve_single_day_idx_from_text(swap_req.driver1Day, block_res=mut_res)
            )
            fallback_d2 = (
                int(swap_req.driver2DayIdx)
                if swap_req.driver2DayIdx is not None
                else _resolve_single_day_idx_from_text(swap_req.driver2Day, block_res=mut_res)
            )
            pto_days = sorted(
                {
                    int(idx)
                    for idx in (fallback_d1, fallback_d2)
                    if idx is not None and 0 <= int(idx) < 14
                }
            )
        target_drv_raw = (
            swap_req.driver2
            if _is_pto_or_time_off_entity(swap_req.driver1)
            else swap_req.driver1
        )
        norm_d1 = normalize_driver_name(target_drv_raw)
        d_prof = next((d for d in mut_res.driver_profiles if d.name == norm_d1), None)
        if not revert:
            for d_idx in pto_days:
                if d_prof is not None and d_idx not in d_prof.unavailable_days:
                    d_prof.unavailable_days = sorted(set(d_prof.unavailable_days) | {d_idx})
                for (t_k, v_k, s_k), occ_k in list(grid_mut.items()):
                    if t_k == d_idx and occ_k.lower() == norm_d1.lower():
                        grid_mut[(t_k, v_k, s_k)] = OPEN_SHIFT_LABEL
        else:
            for d_idx in pto_days:
                if d_prof is not None:
                    d_prof.unavailable_days = [x for x in d_prof.unavailable_days if x != d_idx]
                if d_idx in vacated_map:
                    shf_v, veh_v = vacated_map[d_idx]
                    norm_shf_v = _normalize_shift_preserving_seat(shf_v)
                    cur_occ = grid_mut.get((d_idx, veh_v, norm_shf_v), OPEN_SHIFT_LABEL)
                    if is_open_shift_entity(cur_occ) or _is_open_or_unassigned_cell(cur_occ):
                        grid_mut[(d_idx, veh_v, norm_shf_v)] = norm_d1
        assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
            grid_mut, mut_res.fleet, mut_res.driver_profiles, mut_res.cycle_dates
        )
        mut_res.assignments = assignments
        mut_res.grid_lookup = clean_grid
        mut_res.driver_lookup = driver_lookup
        return mut_res

    resolved_d1_idx = (
        int(swap_req.driver1DayIdx)
        if swap_req.driver1DayIdx is not None
        else _resolve_single_day_idx_from_text(swap_req.driver1Day, block_res=mut_res)
    )
    resolved_d2_idx = (
        int(swap_req.driver2DayIdx)
        if swap_req.driver2DayIdx is not None
        else _resolve_single_day_idx_from_text(swap_req.driver2Day, block_res=mut_res)
    )

    is_pickup_mode = (
        swap_req.openShiftRequestMode == "pickup"
        or (
            resolved_d1_idx is None
            and is_open_shift_entity(swap_req.driver2)
            and resolved_d2_idx is not None
        )
    )
    is_giveaway_mode = _is_shift_giveaway_request(swap_req)

    if is_giveaway_mode and resolved_d1_idx is not None:
        day1 = int(resolved_d1_idx)
        res_v1, res_s1_key = _resolve_slot_veh_and_shift_key(
            grid_mut,
            mut_res.fleet,
            day1,
            swap_req.driver1Shift,
            swap_req.driver2 if revert else swap_req.driver1,
            d1_veh or d2_veh,
        )
        norm_d1 = normalize_driver_name(swap_req.driver1)
        norm_d2 = normalize_driver_name(swap_req.driver2)
        if not revert:
            for (t_k, v_k, s_k), occ_k in list(grid_mut.items()):
                if t_k == day1 and (v_k != res_v1 or s_k != res_s1_key) and occ_k.lower() == norm_d2.lower():
                    grid_mut[(t_k, v_k, s_k)] = OPEN_SHIFT_LABEL
            grid_mut[(day1, res_v1, res_s1_key)] = norm_d2
        else:
            grid_mut[(day1, res_v1, res_s1_key)] = norm_d1
    elif is_pickup_mode and resolved_d2_idx is not None:
        t_day = int(resolved_d2_idx)
        res_v2, res_s2_key = _resolve_slot_veh_and_shift_key(
            grid_mut,
            mut_res.fleet,
            t_day,
            swap_req.driver2Shift,
            swap_req.driver1 if revert else swap_req.driver2,
            d2_veh,
        )
        grid_mut[(t_day, res_v2, res_s2_key)] = (
            OPEN_SHIFT_LABEL if revert else normalize_driver_name(swap_req.driver1)
        )
    elif resolved_d1_idx is not None and resolved_d2_idx is not None:
        day1 = int(resolved_d1_idx)
        day2 = int(resolved_d2_idx)
        res_v1, res_s1_key = _resolve_slot_veh_and_shift_key(
            grid_mut,
            mut_res.fleet,
            day1,
            swap_req.driver1Shift,
            swap_req.driver2 if revert else swap_req.driver1,
            d1_veh,
        )
        res_v2, res_s2_key = _resolve_slot_veh_and_shift_key(
            grid_mut,
            mut_res.fleet,
            day2,
            swap_req.driver2Shift,
            swap_req.driver1 if revert else swap_req.driver2,
            d2_veh,
        )
        if not revert:
            occ1 = (
                OPEN_SHIFT_LABEL
                if (is_open_shift_entity(swap_req.driver2) or _is_pto_or_time_off_entity(swap_req.driver2))
                else normalize_driver_name(swap_req.driver2)
            )
            occ2 = (
                OPEN_SHIFT_LABEL
                if is_open_shift_entity(swap_req.driver1)
                else normalize_driver_name(swap_req.driver1)
            )
        else:
            occ1 = (
                OPEN_SHIFT_LABEL
                if is_open_shift_entity(swap_req.driver1)
                else normalize_driver_name(swap_req.driver1)
            )
            occ2 = (
                OPEN_SHIFT_LABEL
                if (is_open_shift_entity(swap_req.driver2) or _is_pto_or_time_off_entity(swap_req.driver2))
                else normalize_driver_name(swap_req.driver2)
            )
        grid_mut[(day1, res_v1, res_s1_key)] = occ1
        if not _is_pto_or_time_off_entity(swap_req.driver2):
            grid_mut[(day2, res_v2, res_s2_key)] = occ2

    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
        grid_mut, mut_res.fleet, mut_res.driver_profiles, mut_res.cycle_dates
    )
    mut_res.assignments = assignments
    mut_res.grid_lookup = clean_grid
    mut_res.driver_lookup = driver_lookup
    return mut_res


async def _execute_swap_status_update(
    request_id: str,
    payload: SwapStatusUpdatePayload,
) -> SwapMutationResult:
    """Updates a swap request's approval status across primary and/or stacked blocks."""
    async with get_db_session() as session:
        swap_orm = await session.get(SwapRequest, request_id.strip())
        primary_cd_orm = await session.get(CycleDateConfigORM, 1)
        primary_week_of = (
            primary_cd_orm.week1_start.isoformat()
            if primary_cd_orm is not None
            else "2026-10-25"
        )

        stacked_wrapper = await _load_json_meta_row(session, STACKED_BLOCKS_META_ID)
        blocks_raw: List[Dict[str, Any]] = (
            list(stacked_wrapper.get("blocks", []))
            if isinstance(stacked_wrapper, dict)
            else []
        )
        matching_idx = (
            next(
                (
                    idx
                    for idx, b in enumerate(blocks_raw)
                    if str(b.get("block_id", "")) == swap_orm.weekOf
                    or str((b.get("cycle_dates") or {}).get("week1_start", "")) == swap_orm.weekOf
                ),
                None,
            )
            if (swap_orm is not None and swap_orm.weekOf)
            else None
        )

        # Case 1: Request targets a stacked (non-primary) schedule block
        if (
            swap_orm is not None
            and swap_orm.weekOf
            and swap_orm.weekOf != primary_week_of
            and matching_idx is not None
        ):
            prev_status = swap_orm.status
            new_status = payload.status
            target_res = _deserialize_schedule_result(blocks_raw[matching_idx])
            sched_updated = False

            if new_status == "Approved":
                target_res = _apply_swap_or_revert_on_schedule_result(
                    target_res, swap_orm, revert=False
                )
                sched_updated = True
            elif prev_status == "Approved" and new_status in ("Declined", "Pending"):
                target_res = _apply_swap_or_revert_on_schedule_result(
                    target_res, swap_orm, revert=True
                )
                sched_updated = True

            if sched_updated:
                blocks_raw[matching_idx] = _serialize_schedule_result(
                    target_res,
                    block_label=str(blocks_raw[matching_idx].get("block_label", "")),
                    notes=str(blocks_raw[matching_idx].get("notes", "")),
                )
                await _save_json_meta_row(
                    session,
                    STACKED_BLOCKS_META_ID,
                    status_label=f"STACKED_BLOCKS ({len(blocks_raw)})",
                    payload={"blocks": blocks_raw},
                )

            swap_orm.status = new_status
            swap_orm.updatedAt = datetime.now()
            await session.commit()

            email_info = (
                send_status_notification_email(swap_orm, new_status)
                if new_status in ("Approved", "Declined") and prev_status != new_status
                else {"sent": False, "recipients": [], "error": None}
            )
            return SwapMutationResult(
                success=True,
                id=swap_orm.id,
                status=new_status,
                scheduleUpdated=sched_updated,
                emailSent=bool(email_info.get("sent", False)),
                recipients=list(email_info.get("recipients", [])),
                emailError=email_info.get("error"),
                request=SwapRequestResponse(**swap_orm.to_dict()),
            )

        # Case 2: Request targets the primary schedule block (or fell back to a stale weekOf not in stacked_blocks)
        if swap_orm is not None and matching_idx is None and swap_orm.weekOf != primary_week_of:
            swap_orm.weekOf = primary_week_of

        # If STACKED_BLOCKS_META_ID also mirrors the primary block, keep it synced too
        if swap_orm is not None and matching_idx is not None:
            prev_status_blk = swap_orm.status
            new_status_blk = payload.status
            target_res = _deserialize_schedule_result(blocks_raw[matching_idx])
            if new_status_blk == "Approved":
                target_res = _apply_swap_or_revert_on_schedule_result(
                    target_res, swap_orm, revert=False
                )
                blocks_raw[matching_idx] = _serialize_schedule_result(
                    target_res,
                    block_label=str(blocks_raw[matching_idx].get("block_label", "")),
                    notes=str(blocks_raw[matching_idx].get("notes", "")),
                )
                await _save_json_meta_row(
                    session,
                    STACKED_BLOCKS_META_ID,
                    status_label=f"STACKED_BLOCKS ({len(blocks_raw)})",
                    payload={"blocks": blocks_raw},
                )
            elif prev_status_blk == "Approved" and new_status_blk in ("Declined", "Pending"):
                target_res = _apply_swap_or_revert_on_schedule_result(
                    target_res, swap_orm, revert=True
                )
                blocks_raw[matching_idx] = _serialize_schedule_result(
                    target_res,
                    block_label=str(blocks_raw[matching_idx].get("block_label", "")),
                    notes=str(blocks_raw[matching_idx].get("notes", "")),
                )
                await _save_json_meta_row(
                    session,
                    STACKED_BLOCKS_META_ID,
                    status_label=f"STACKED_BLOCKS ({len(blocks_raw)})",
                    payload={"blocks": blocks_raw},
                )

        return await update_swap_status_db(request_id, payload, session)


async def _execute_time_off_submit(
    driver_name: str,
    week_of_iso: str,
    selected_day_indices: List[int],
    block_res: ScheduleResult,
    reason_notes: str,
) -> SwapRequestResponse:
    """Creates and persists a Time-Off / PTO / Drop-Shift request in `swap_requests`."""
    await init_db()
    async with get_db_session() as session:
        req_id = await _generate_next_swap_id(session)

        resolved_week_of = (
            block_res.cycle_dates.week1_start.isoformat()
            if (block_res is not None and block_res.cycle_dates is not None)
            else week_of_iso
        )
        day_map = {d[0]: d for d in block_res.cycle_dates.day_labels}
        norm_drv = normalize_driver_name(driver_name)
        sorted_days = sorted(set(int(d) for d in selected_day_indices if 0 <= int(d) < 14))

        day_labels_list: List[str] = []
        shifts_summary_list: List[str] = []
        vacated_tokens: List[str] = []
        first_veh = ""

        for d_idx in sorted_days:
            _, wk_n, d_lbl, _ = day_map.get(d_idx, (d_idx, (d_idx // 7) + 1, f"Day {d_idx}", ""))
            day_labels_list.append(f"{d_lbl} (W{wk_n})")
            exact_seat_info = _get_driver_exact_seat_key_on_day(block_res, norm_drv, d_idx)
            if exact_seat_info is not None:
                exact_shf_key, veh_id, seat_num = exact_seat_info
                c_size = _get_vehicle_crew_size(veh_id, result=block_res)
                seat_tag = f" (Seat {seat_num})" if c_size == 2 else ""
                shifts_summary_list.append(
                    f"{d_lbl}: Drop {normalize_raw_shift(exact_shf_key)}{seat_tag} Van {veh_id}"
                )
                vacated_tokens.append(f"{d_idx}:{exact_shf_key}:{veh_id}")
                if not first_veh:
                    first_veh = veh_id
            else:
                shifts_summary_list.append(f"{d_lbl}: Unscheduled PTO")

        d1_day_str = ", ".join(day_labels_list)[:64]
        d1_shift_str = (
            f"Drop {len(vacated_tokens)} Shift(s) + PTO"
            if vacated_tokens
            else f"Time Off ({len(sorted_days)} Day{'s' if len(sorted_days) != 1 else ''})"
        )[:64]
        d2_day_str = (
            f"Vacate {len(vacated_tokens)} Van(s) to OPEN & Lock PTO"
            if vacated_tokens
            else "Lock Requested Day(s) Off as PTO"
        )[:64]

        pto_tag = f"[PTO_DAYS:{','.join(str(x) for x in sorted_days)}]"
        vac_tag = f" [VACATED:{','.join(vacated_tokens)}]" if vacated_tokens else ""
        detail_str = "; ".join(shifts_summary_list)
        clean_reason = reason_notes.strip()
        full_notes = f"Time Off Request ({detail_str})"
        if clean_reason:
            full_notes += f" • Reason: {clean_reason}"
        full_notes += f" {pto_tag}{vac_tag}"

        new_row = SwapRequest(
            id=req_id,
            submittedAt=date.today().isoformat(),
            weekOf=resolved_week_of,
            driver1=norm_drv,
            driver2=TIME_OFF_PARTNER_KEY,
            driver1DayIdx=sorted_days[0],
            driver1Day=d1_day_str,
            driver1Shift=d1_shift_str,
            driver1Vehicle=first_veh,
            driver2DayIdx=sorted_days[-1],
            driver2Day=d2_day_str,
            driver2Shift="PTO / Unavailability",
            driver2Vehicle="",
            openShiftRequestMode="swap",
            notes=full_notes,
            status="Pending",
        )
        attempted_ids: set[str] = set()
        for attempt in range(3):
            if attempt > 0:
                new_row.id = await _generate_next_swap_id(session, exclude_ids=attempted_ids)
            attempted_ids.add(new_row.id)
            session.add(new_row)
            try:
                await session.commit()
                break
            except IntegrityError:
                await session.rollback()
                if attempt == 2:
                    raise
        return SwapRequestResponse(**new_row.to_dict())


async def _execute_list_swaps(
    status_filter: Optional[str] = None,
    week_of: Optional[str] = None,
) -> List[SwapRequestResponse]:
    """Loads submitted shift swap and open shift requests inside a managed `AsyncSession`."""
    async with get_db_session() as session:
        return await list_swap_requests_db(
            session,
            status_filter=status_filter,
            week_of=week_of,
        )


async def _execute_mark_slot_open(
    day_idx: int,
    vehicle_id: str,
    shift: str,
    block_week_of: Optional[str] = None,
) -> None:
    """Manager utility: Vacates a specific slot and marks it as OPEN (Unfilled)."""
    async with get_db_session() as session:
        primary_cd_orm = await session.get(CycleDateConfigORM, 1)
        primary_week_of = (
            primary_cd_orm.week1_start.isoformat()
            if primary_cd_orm is not None
            else "2026-10-25"
        )

        if block_week_of and block_week_of != primary_week_of:
            stacked_wrapper = await _load_json_meta_row(session, STACKED_BLOCKS_META_ID)
            blocks_raw: List[Dict[str, Any]] = (
                list(stacked_wrapper.get("blocks", []))
                if isinstance(stacked_wrapper, dict)
                else []
            )
            for idx, b in enumerate(blocks_raw):
                b_wk = str(b.get("block_id") or (b.get("cycle_dates") or {}).get("week1_start", ""))
                if b_wk == block_week_of:
                    b_res = _deserialize_schedule_result(b)
                    b_res.grid_lookup[(day_idx, vehicle_id, shift)] = OPEN_SHIFT_LABEL
                    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
                        b_res.grid_lookup, b_res.fleet, b_res.driver_profiles, b_res.cycle_dates
                    )
                    b_res.assignments = assignments
                    b_res.grid_lookup = clean_grid
                    b_res.driver_lookup = driver_lookup
                    blocks_raw[idx] = _serialize_schedule_result(
                        b_res,
                        block_label=str(b.get("block_label", "")),
                        notes=str(b.get("notes", "")),
                    )
                    await _save_json_meta_row(
                        session,
                        STACKED_BLOCKS_META_ID,
                        status_label=f"STACKED_BLOCKS ({len(blocks_raw)})",
                        payload={"blocks": blocks_raw},
                    )
                    await session.commit()
                    return

        existing_stmt = select(AssignmentRecordORM).where(
            and_(
                AssignmentRecordORM.day_idx == day_idx,
                AssignmentRecordORM.vehicle == vehicle_id,
                AssignmentRecordORM.shift == shift,
            )
        )
        existing_orm = (await session.execute(existing_stmt)).scalars().first()
        vacated_driver = existing_orm.driver if existing_orm is not None else None
        if existing_orm is not None:
            await session.delete(existing_orm)

        meta_orm = await session.get(ActiveScheduleMetadataORM, 1)
        if meta_orm is not None:
            grid_serialized = dict(meta_orm.grid_lookup_serialized or {})
            driver_serialized = dict(meta_orm.driver_lookup_serialized or {})
            grid_serialized[f"{day_idx}|{vehicle_id}|{shift}"] = OPEN_SHIFT_LABEL
            if vacated_driver:
                driver_serialized[f"{vacated_driver}|{day_idx}"] = ["OFF", "—"]
            await _persist_active_schedule_metadata_in_db(
                session, meta_orm, grid_serialized, driver_serialized
            )
        await session.commit()


class CallOutRecordResponse(BaseModel):
    """Serialized `CallOutRecordORM` representation for the UI and 60-Day Analytics tab."""

    id: int
    weekOf: str
    dayIdx: int
    dayLabel: str
    calendarDate: str
    vehicle: str
    shift: str
    driver: str
    vacatedToOpen: bool
    notes: str
    createdAt: str


async def _execute_mark_slot_called_out(
    day_idx: int,
    vehicle_id: str,
    shift: str,
    driver_name: str,
    block_week_of: Optional[str] = None,
    vacate_to_open: bool = False,
    notes: str = "",
) -> CallOutRecordResponse:
    """Marks a scheduled shift as 'Called Out' for `driver_name`."""
    await init_db()
    norm_drv = normalize_driver_name(driver_name)
    grid_cell_val = OPEN_SHIFT_LABEL if vacate_to_open else _format_called_out_cell(norm_drv)

    async with get_db_session() as session:
        primary_cd_orm = await session.get(CycleDateConfigORM, 1)
        primary_week_of = (
            primary_cd_orm.week1_start.isoformat()
            if primary_cd_orm is not None
            else "2026-10-25"
        )
        target_week_of = block_week_of or primary_week_of

        try:
            blk_start_dt = date.fromisoformat(target_week_of[:10])
        except Exception:
            blk_start_dt = date(2026, 10, 25)
        day_tuples = generate_day_labels(blk_start_dt, 14)
        day_map = {d[0]: d for d in day_tuples}
        _, _, short_lbl, iso_dt = day_map.get(
            day_idx, (day_idx, (day_idx // 7) + 1, f"Day {day_idx}", target_week_of)
        )

        existing_co_stmt = select(CallOutRecordORM).where(
            and_(
                CallOutRecordORM.calendar_date == iso_dt,
                func.lower(CallOutRecordORM.driver) == norm_drv.lower(),
                CallOutRecordORM.vehicle == vehicle_id,
                CallOutRecordORM.shift == shift,
            )
        )
        co_orm = (await session.execute(existing_co_stmt)).scalars().first()
        if co_orm is not None:
            co_orm.vacated_to_open = bool(vacate_to_open)
            co_orm.notes = notes.strip() or co_orm.notes
            co_orm.created_at = datetime.now()
        else:
            co_orm = CallOutRecordORM(
                week_of=target_week_of,
                day_idx=int(day_idx),
                day_label=short_lbl,
                calendar_date=iso_dt,
                vehicle=vehicle_id,
                shift=shift,
                driver=norm_drv,
                vacated_to_open=bool(vacate_to_open),
                notes=notes.strip(),
            )
            session.add(co_orm)
        await session.flush()

        if block_week_of and block_week_of != primary_week_of:
            stacked_wrapper = await _load_json_meta_row(session, STACKED_BLOCKS_META_ID)
            blocks_raw: List[Dict[str, Any]] = (
                list(stacked_wrapper.get("blocks", []))
                if isinstance(stacked_wrapper, dict)
                else []
            )
            for idx, b in enumerate(blocks_raw):
                b_wk = str(b.get("block_id") or (b.get("cycle_dates") or {}).get("week1_start", ""))
                if b_wk == block_week_of:
                    b_res = _deserialize_schedule_result(b)
                    b_res.grid_lookup[(day_idx, vehicle_id, shift)] = grid_cell_val
                    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
                        b_res.grid_lookup, b_res.fleet, b_res.driver_profiles, b_res.cycle_dates
                    )
                    b_res.assignments = assignments
                    b_res.grid_lookup = clean_grid
                    b_res.driver_lookup = driver_lookup
                    blocks_raw[idx] = _serialize_schedule_result(
                        b_res,
                        block_label=str(b.get("block_label", "")),
                        notes=str(b.get("notes", "")),
                    )
                    await _save_json_meta_row(
                        session,
                        STACKED_BLOCKS_META_ID,
                        status_label=f"STACKED_BLOCKS ({len(blocks_raw)})",
                        payload={"blocks": blocks_raw},
                    )
                    await session.commit()
                    await session.refresh(co_orm)
                    return CallOutRecordResponse(**co_orm.to_dict())

        existing_stmt = select(AssignmentRecordORM).where(
            and_(
                AssignmentRecordORM.day_idx == day_idx,
                AssignmentRecordORM.vehicle == vehicle_id,
                AssignmentRecordORM.shift == shift,
            )
        )
        existing_orm = (await session.execute(existing_stmt)).scalars().first()
        if existing_orm is not None:
            await session.delete(existing_orm)

        meta_orm = await session.get(ActiveScheduleMetadataORM, 1)
        if meta_orm is not None:
            grid_serialized = dict(meta_orm.grid_lookup_serialized or {})
            driver_serialized = dict(meta_orm.driver_lookup_serialized or {})
            grid_serialized[f"{day_idx}|{vehicle_id}|{shift}"] = grid_cell_val
            base_shf = normalize_raw_shift(shift)
            driver_serialized[f"{norm_drv}|{day_idx}"] = (
                ["OFF", "—"] if vacate_to_open else [f"CALLED OUT ({base_shf})", vehicle_id]
            )
            await _persist_active_schedule_metadata_in_db(
                session, meta_orm, grid_serialized, driver_serialized
            )

        await session.commit()
        await session.refresh(co_orm)
        return CallOutRecordResponse(**co_orm.to_dict())


async def _execute_list_call_out_records(
    week_of: Optional[str] = None,
) -> List[CallOutRecordResponse]:
    """Loads all persisted `CallOutRecordORM` rows from PostgreSQL."""
    await init_db()
    async with get_db_session() as session:
        stmt = select(CallOutRecordORM).order_by(
            CallOutRecordORM.calendar_date.desc(),
            CallOutRecordORM.id.desc(),
        )
        if week_of:
            stmt = stmt.where(CallOutRecordORM.week_of == week_of)
        rows = (await session.execute(stmt)).scalars().all()
        return [CallOutRecordResponse(**r.to_dict()) for r in rows]


async def _execute_clear_call_out_record(
    calendar_date: str,
    driver_name: str,
    day_idx: int,
    vehicle_id: str,
    shift_key: str,
    block_week_of: Optional[str] = None,
    restore_driver_to_slot: bool = True,
) -> None:
    """Deletes a call-out record and optionally restores the driver onto the schedule slot."""
    await init_db()
    norm_drv = normalize_driver_name(driver_name)
    async with get_db_session() as session:
        await session.execute(
            delete(CallOutRecordORM).where(
                and_(
                    CallOutRecordORM.calendar_date == calendar_date[:10],
                    func.lower(CallOutRecordORM.driver) == norm_drv.lower(),
                )
            )
        )

        if restore_driver_to_slot:
            primary_cd_orm = await session.get(CycleDateConfigORM, 1)
            primary_week_of = (
                primary_cd_orm.week1_start.isoformat()
                if primary_cd_orm is not None
                else "2026-10-25"
            )
            if block_week_of and block_week_of != primary_week_of:
                stacked_wrapper = await _load_json_meta_row(session, STACKED_BLOCKS_META_ID)
                blocks_raw: List[Dict[str, Any]] = (
                    list(stacked_wrapper.get("blocks", []))
                    if isinstance(stacked_wrapper, dict)
                    else []
                )
                for idx, b in enumerate(blocks_raw):
                    b_wk = str(b.get("block_id") or (b.get("cycle_dates") or {}).get("week1_start", ""))
                    if b_wk == block_week_of:
                        b_res = _deserialize_schedule_result(b)
                        cur_occ = str(b_res.grid_lookup.get((day_idx, vehicle_id, shift_key), "")).strip()
                        if _is_called_out_cell(cur_occ) or _is_open_or_unassigned_cell(cur_occ):
                            b_res.grid_lookup[(day_idx, vehicle_id, shift_key)] = norm_drv
                        assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
                            b_res.grid_lookup, b_res.fleet, b_res.driver_profiles, b_res.cycle_dates
                        )
                        b_res.assignments = assignments
                        b_res.grid_lookup = clean_grid
                        b_res.driver_lookup = driver_lookup
                        blocks_raw[idx] = _serialize_schedule_result(
                            b_res,
                            block_label=str(b.get("block_label", "")),
                            notes=str(b.get("notes", "")),
                        )
                        await _save_json_meta_row(
                            session,
                            STACKED_BLOCKS_META_ID,
                            status_label=f"STACKED_BLOCKS ({len(blocks_raw)})",
                            payload={"blocks": blocks_raw},
                        )
                        break
            else:
                day_labels = await _resolve_cycle_day_metadata(session)
                day_labels_map = {d[0]: d for d in day_labels}
                meta_orm = await session.get(ActiveScheduleMetadataORM, 1)
                grid_serialized: Dict[str, str] = (
                    dict(meta_orm.grid_lookup_serialized)
                    if (meta_orm and meta_orm.grid_lookup_serialized)
                    else {}
                )
                cell_key = f"{day_idx}|{vehicle_id}|{shift_key}"
                cur_val = grid_serialized.get(cell_key, "")
                if _is_called_out_cell(cur_val) or _is_open_or_unassigned_cell(cur_val) or not cur_val:
                    await _set_slot_occupant_in_db(
                        session=session,
                        day_idx=day_idx,
                        vehicle_id=vehicle_id,
                        raw_shift=shift_key,
                        new_occupant=norm_drv,
                        day_labels_map=day_labels_map,
                        grid_serialized=grid_serialized,
                    )
                    driver_serialized = await _rebuild_driver_lookup_serialized(
                        session, horizon=len(day_labels)
                    )
                    await _persist_active_schedule_metadata_in_db(
                        session, meta_orm, grid_serialized, driver_serialized
                    )

        await session.commit()
