"""Driver Shift Swap & Open Shift Service Layer & Pydantic Schemas for Standalone Streamlit + Neon PostgreSQL."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from src.attendance_time import coerce_db_utc_datetime, normalize_aware_utc_datetime
from src.auth import (
    AuthContext,
    AuthorizationError,
    require_driver_pin,
    require_manager,
    require_passcode,
    verify_session_driver_pin_current,
    verify_session_passcode_current,
)
from src.database import (
    ARCHIVE_SNAPSHOTS_META_ID,
    EMAIL_SETTINGS_META_ID,
    PRIMARY_ACTIVE_META_ID,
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
    _evaluate_driver_consecutive_streak,
    _extract_pto_days_and_slots,
    _is_shift_giveaway_request,
    _is_time_off_request,
)
from src.models import (
    ALL_VEHICLES,  # noqa: F401
    DRIVER_EMAILS,
    DRIVER_NAME_ALIASES,  # noqa: F401
    MAX_CONSECUTIVE_DAYS_LIMIT,
    OPEN_SHIFT_LABEL,
    OPEN_SHIFTS_KEY,
    SEAT_2_SUFFIX,
    TIME_OFF_PARTNER_KEY,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _format_called_out_cell,
    _get_driver_exact_seat_key_on_day,
    _get_vehicle_crew_size,
    _is_called_out_cell,
    _is_called_out_label,
    _is_open_or_unassigned_cell,
    _normalize_crew_size,
    _normalize_shift_preserving_seat,
    _ordinal,
    _parse_shift_and_seat,
    _shift_key_for_seat,
    generate_day_labels,
    get_hub_today,
    is_open_shift_entity,
    is_synthetic_slot_status,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
    normalize_raw_shift,
)
from src.serialization import (
    _deserialize_schedule_result,
    _rebuild_assignments_and_lookups_from_grid,
    _serialize_schedule_result,
)
from src.state_persistence import (
    _decode_meta_payload,
    _load_json_meta_row,
    _save_json_meta_row,
)

logger = logging.getLogger(__name__)

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


class SwapConflictError(ValueError):
    """Raised on terminal/duplicate status transitions, occupant mismatch, or same-day double-bookings."""


def _pacific_today_iso() -> str:
    """Returns today's operational calendar date in `America/Los_Angeles` as `YYYY-MM-DD`."""
    return datetime.now(PACIFIC_TZ).date().isoformat()


async def _enforce_db_version_rechecks(
    ctx: AuthContext,
    session: AsyncSession,
    *,
    current_passcode_version: int | None,
    current_pin_version: int | None,
    check_pin: bool = True,
) -> None:
    """
    Fail-closed DB version re-validation (`B2`) for non-manager sessions whenever
    explicit version arguments are omitted by callers.
    """
    if ctx.is_manager:
        return
    if current_passcode_version is None:
        await verify_session_passcode_current(ctx, session=session)
    if check_pin:
        if current_pin_version is None:
            await verify_session_driver_pin_current(ctx, session=session)
        elif ctx.driver_pin_verified and ctx.driver_name:
            require_driver_pin(
                ctx.driver_name,
                ctx,
                current_pin_version=current_pin_version,
                allow_manager=True,
            )


async def _load_json_meta_row_fresh(
    session: AsyncSession,
    row_id: int,
) -> dict[str, Any] | None:
    """Reads `ActiveScheduleMetadataORM(id=row_id)` unlocked with `populate_existing=True`."""
    stmt = (
        select(ActiveScheduleMetadataORM)
        .where(ActiveScheduleMetadataORM.id == row_id)
        .execution_options(populate_existing=True)
    )
    meta_orm = (await session.execute(stmt)).scalars().first()
    return _decode_meta_payload(meta_orm)


async def _load_email_and_crew_snapshot_from_db(
    session: AsyncSession,
) -> tuple[dict[str, str], dict[str, Any], dict[str, int]]:
    """
    Loads `(driver_email_map, persisted_smtp_config, vehicle_crew_sizes)` from PostgreSQL
    `EMAIL_SETTINGS_META_ID` (`id=5`) without touching `st.session_state` on `_bg_loop`.
    """
    bundle = await _load_json_meta_row_fresh(session, EMAIL_SETTINGS_META_ID)
    driver_emails = dict(DRIVER_EMAILS)
    smtp_cfg: dict[str, Any] = {}
    crew_sizes: dict[str, int] = {}
    if isinstance(bundle, dict):
        raw_emails = bundle.get("custom_driver_emails")
        if isinstance(raw_emails, dict):
            for k, v in raw_emails.items():
                if k and v is not None:
                    driver_emails[str(k).strip()] = str(v).strip()
        raw_smtp = bundle.get("smtp_config")
        if isinstance(raw_smtp, dict):
            smtp_cfg = {
                str(k): v
                for k, v in raw_smtp.items()
                if str(k).strip().lower() not in ("password", "smtp_password")
            }
        raw_crew = bundle.get("vehicle_crew_sizes")
        if isinstance(raw_crew, dict):
            crew_sizes = {str(k): _normalize_crew_size(v) for k, v in raw_crew.items()}
    return driver_emails, smtp_cfg, crew_sizes


async def _assert_swap_matches_primary_cycle(
    session: AsyncSession,
    swap_req: SwapRequest,
) -> None:
    """
    Enforces `weekOf == primary_week_of` before mutating the live primary schedule (`H9`),
    raising `LookupError` if a stacked or archived cycle request is passed directly.
    """
    cd_orm = await session.get(CycleDateConfigORM, 1)
    if cd_orm is None or cd_orm.week1_start is None:
        return
    primary_week_of = cd_orm.week1_start.isoformat()
    req_week_of = str(swap_req.weekOf or "").strip()
    if req_week_of and req_week_of != primary_week_of:
        raise LookupError(
            f"SwapRequest '{swap_req.id}' targets cycle '{req_week_of}', which does not "
            f"match the live primary cycle '{primary_week_of}'; refusing to mutate primary schedule."
        )


# ==============================================================================
# 1. HELPER UTILITIES (TOKEN NORMALIZATION & VEHICLE/SHIFT RESOLUTION)
# ==============================================================================


def _is_pto_or_time_off_entity(name_or_req: Any, notes: str | None = "") -> bool:
    """
    Returns True if `name_or_req` represents a Time-Off / PTO / Drop-Shift request.
    Reads structured `request_kind` / entity token ONLY — never inspects user `notes`.
    """
    del notes  # Intentionally unused: free-text notes must never hijack classification
    if _is_time_off_request(name_or_req):
        return True
    if hasattr(name_or_req, "driver2"):
        raw_name = getattr(name_or_req, "driver2", "")
    else:
        raw_name = name_or_req
    s_up = str(raw_name or "").strip().upper()
    return (
        s_up == TIME_OFF_PARTNER_KEY.upper()
        or "TIME OFF" in s_up
        or s_up in {"PTO", "DROP SHIFT", "UNAVAILABLE"}
    )


def _occupant_matches_driver(cell_value: str | None, norm_driver: str) -> bool:
    """Returns True iff `cell_value` is a live worked assignment belonging to `norm_driver`."""
    raw = str(cell_value or "").strip()
    if (
        not raw
        or is_synthetic_slot_status(raw)
        or is_open_shift_entity(raw)
        or _is_called_out_cell(raw)
    ):
        return False
    return normalize_driver_name(raw).strip().lower() == norm_driver.strip().lower()


def _resolve_single_day_idx_from_text(
    day_text: str | None,
    day_labels: list[tuple[int, int, str, str]] | None = None,
    block_res: ScheduleResult | None = None,
) -> int | None:
    """
    Resolves a 0-based day index from human-readable day strings such as
    `'Thu 29th (W1)'`, `'Sun 1st (W2)'`, or `'Day 4'` when `driver1DayIdx` / `driver2DayIdx` is None.
    """
    if not day_text:
        return None
    raw = str(day_text).strip()
    if not raw:
        return None

    labels_source: list[tuple[int, int, str, str]] = (
        list(block_res.cycle_dates.day_labels)
        if (block_res is not None and block_res.cycle_dates is not None)
        else list(day_labels or [])
    )
    horizon = len(labels_source) if labels_source else 14

    m_day_num = re.search(r"\bDay\s*(\d{1,2})\b", raw, flags=re.IGNORECASE)
    if m_day_num:
        val = int(m_day_num.group(1))
        if 0 <= val < horizon:
            return val

    raw_low = raw.lower()
    for d_idx, wk_num, short_lbl, iso_dt in labels_source:
        short_low = str(short_lbl).strip().lower()
        if iso_dt and str(iso_dt).lower() in raw_low:
            return int(d_idx)
        if (
            short_low
            and short_low in raw_low
            and (
                f"w{wk_num}" in raw_low
                or f"w{wk_num + 2}" in raw_low
                or "(" not in raw_low
            )
        ):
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
    """Payload for submitting a new shift swap, 1-way shift giveaway, open shift pickup, or PTO request."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str | None = None
    submittedAt: str | None = None
    weekOf: str = Field(default="2026-10-25")
    driver1: str
    driver2: str
    driver1DayIdx: int | None = None
    driver1Day: str | None = None
    driver1Shift: str = Field(default="")
    driver1Vehicle: str | None = ""
    driver2DayIdx: int | None = None
    driver2Day: str | None = None
    driver2Shift: str = Field(default="")
    driver2Vehicle: str | None = ""
    openShiftRequestMode: Literal["pickup", "swap", "giveaway"] = Field(default="swap")
    requestKind: Literal["swap", "pickup", "giveaway", "time_off"] | None = None
    ptoDayIndices: list[int] | None = None
    vacatedSlots: list[dict[str, Any]] | None = None
    notes: str = Field(default="")
    status: Literal["Pending", "Approved", "Declined"] = Field(default="Pending")

    @model_validator(mode="after")
    def validate_open_shift_mode_and_indices(self) -> SwapRequestCreatePayload:
        d1_clean = self.driver1.strip()
        d2_clean = self.driver2.strip()
        if not d1_clean or not d2_clean:
            raise ValueError("Both driver1 and driver2 (or OPEN SHIFTS) are required.")
        if d1_clean.lower() == d2_clean.lower():
            raise ValueError("driver1 and driver2 cannot be identical.")

        has_open_partner = is_open_shift_entity(d1_clean) or is_open_shift_entity(
            d2_clean
        )
        is_pto = self.requestKind == "time_off" or _is_pto_or_time_off_entity(d2_clean)

        if is_pto:
            self.requestKind = "time_off"
            self.openShiftRequestMode = "swap"
            if self.ptoDayIndices is not None:
                clean_days = sorted({int(d) for d in self.ptoDayIndices if int(d) >= 0})
                if not clean_days:
                    raise ValueError(
                        "Time-off requests require at least one valid day index."
                    )
                self.ptoDayIndices = clean_days
                if self.driver1DayIdx is None:
                    self.driver1DayIdx = clean_days[0]
                if self.driver2DayIdx is None:
                    self.driver2DayIdx = clean_days[-1]
            elif self.driver1DayIdx is None:
                raise ValueError(
                    "Time-off requests require ptoDayIndices or driver1DayIdx."
                )
            return self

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
            and self.driver1DayIdx is not None
            and self.driver2DayIdx is None
        ):
            self.openShiftRequestMode = "giveaway"

        if self.openShiftRequestMode == "pickup":
            if not has_open_partner:
                raise ValueError(
                    "openShiftRequestMode='pickup' requires one side to be 'OPEN SHIFTS'."
                )
            if is_open_shift_entity(self.driver1) and not is_open_shift_entity(
                self.driver2
            ):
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
            self.requestKind = "pickup"
        elif self.openShiftRequestMode == "giveaway":
            if has_open_partner:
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
            self.requestKind = "giveaway"
        else:
            if self.driver1DayIdx is None or self.driver2DayIdx is None:
                raise ValueError(
                    "openShiftRequestMode='swap' requires both driver1DayIdx and driver2DayIdx (0..13)."
                )
            if not (0 <= int(self.driver1DayIdx) < 14) or not (
                0 <= int(self.driver2DayIdx) < 14
            ):
                raise ValueError(
                    "driver1DayIdx and driver2DayIdx must be between 0 and 13."
                )
            self.requestKind = "swap"

        return self


class SwapStatusUpdatePayload(BaseModel):
    """Payload for updating a swap request's approval status."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    status: Literal["Pending", "Approved", "Declined"]
    request: SwapRequestCreatePayload | None = None


class SwapRequestResponse(BaseModel):
    """Serialized `SwapRequest` representation returned to the Streamlit UI."""

    id: str
    submittedAt: str
    weekOf: str
    driver1: str
    driver1Day: str
    driver1DayIdx: int | None
    driver1Shift: str
    driver1Vehicle: str
    driver2: str
    driver2Day: str
    driver2DayIdx: int | None
    driver2Shift: str
    driver2Vehicle: str
    openShiftRequestMode: str
    requestKind: str | None = None
    ptoDayIndices: list[int] | None = None
    vacatedSlots: list[dict[str, Any]] | None = None
    submittedByRole: str | None = None
    notes: str
    status: str


class SwapMutationResult(BaseModel):
    """Result schema matching `submitSwapRequestToSheet` and `updateSwapStatusInSheet`."""

    success: bool
    id: str
    status: str
    scheduleUpdated: bool = False
    emailSent: bool = False
    recipients: list[str] = Field(default_factory=list)
    emailError: str | None = None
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
) -> list[tuple[int, int, str, str]]:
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
    meta_orm: ActiveScheduleMetadataORM | None,
) -> str:
    """Determines the target `vehicle_id` for `(day_idx, raw_shift)`."""
    if explicit_vehicle and explicit_vehicle.strip():
        return explicit_vehicle.strip()

    if not is_open_shift_entity(entity_name) and not _is_pto_or_time_off_entity(
        entity_name
    ):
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
        (
            await session.execute(
                select(VehicleSpecORM).order_by(
                    VehicleSpecORM.display_order, VehicleSpecORM.vehicle_id
                )
            )
        )
        .scalars()
        .all()
    )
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
        if (
            v_orm.to_domain().is_active_on_day(day_idx)
            and v_orm.vehicle_id not in assigned_vids
        ):
            return v_orm.vehicle_id

    if meta_orm and meta_orm.grid_lookup_serialized:
        for k_str, val in meta_orm.grid_lookup_serialized.items():
            parts = k_str.split("|")
            if (
                len(parts) == 3
                and parts[0].strip().lstrip("-").isdigit()
                and int(parts[0]) == day_idx
                and parts[2] == raw_shift
                and is_open_shift_entity(val)
            ):
                return parts[1]

    for v_orm in v_rows:
        if v_orm.to_domain().is_active_on_day(day_idx):
            return v_orm.vehicle_id
    if v_rows:
        return v_rows[0].vehicle_id
    if meta_orm and meta_orm.grid_lookup_serialized:
        for k_str in meta_orm.grid_lookup_serialized:
            parts = k_str.split("|")
            if len(parts) == 3 and parts[1].strip():
                return parts[1].strip()
    raise ValueError(
        "Cannot resolve fallback vehicle: no vehicles exist in the live fleet."
    )


async def _resolve_slot_vehicle_and_shift_db(
    session: AsyncSession,
    day_idx: int,
    shift_label_str: str | None,
    entity_name: str,
    explicit_vehicle: str,
    grid_serialized: dict[str, str],
    meta_orm: ActiveScheduleMetadataORM | None,
    *,
    vehicle_crew_sizes: Mapping[str, int] | None = None,
) -> tuple[str, str]:
    """
    Resolves `(vehicle_id, exact_shift_key)` in PostgreSQL, preserving `'Morning'` vs
    `'Morning (Seat 2)'` on 2-person crew vehicles and matching existing `AssignmentRecordORM`
    rows for assigned drivers without reading `st.session_state` on `_bg_loop`.
    """
    base_shf, explicit_seat = _parse_shift_and_seat(shift_label_str)
    has_explicit_seat = bool(
        re.search(r"seat\s*[12]", str(shift_label_str or ""), flags=re.IGNORECASE)
    )
    norm_shf_initial = _normalize_shift_preserving_seat(shift_label_str)

    if not is_open_shift_entity(entity_name) and not _is_pto_or_time_off_entity(
        entity_name
    ):
        norm_drv = normalize_driver_name(entity_name)
        drv_rows = (
            (
                await session.execute(
                    select(AssignmentRecordORM).where(
                        and_(
                            AssignmentRecordORM.day_idx == day_idx,
                            func.lower(AssignmentRecordORM.driver) == norm_drv.lower(),
                        )
                    )
                )
            )
            .scalars()
            .all()
        )
        if drv_rows:
            if explicit_vehicle and explicit_vehicle.strip():
                for r in drv_rows:
                    if str(r.vehicle).strip() == explicit_vehicle.strip():
                        return str(r.vehicle).strip(), _normalize_shift_preserving_seat(
                            r.shift
                        )
            return str(drv_rows[0].vehicle).strip(), _normalize_shift_preserving_seat(
                drv_rows[0].shift
            )

    veh_id = await _resolve_slot_vehicle(
        session, day_idx, norm_shf_initial, entity_name, explicit_vehicle, meta_orm
    )

    if vehicle_crew_sizes is not None:
        c_size = _normalize_crew_size(vehicle_crew_sizes.get(veh_id, 1))
    else:
        _, _, db_crew_map = await _load_email_and_crew_snapshot_from_db(session)
        c_size = _normalize_crew_size(db_crew_map.get(veh_id, 1))
    seat2_key = f"{base_shf}{SEAT_2_SUFFIX}"
    has_seat2_in_grid = f"{day_idx}|{veh_id}|{seat2_key}" in grid_serialized

    if c_size == 2 or has_seat2_in_grid:
        if has_explicit_seat:
            return veh_id, _shift_key_for_seat(base_shf, explicit_seat)
        if not is_open_shift_entity(entity_name) and not _is_pto_or_time_off_entity(
            entity_name
        ):
            norm_d = normalize_driver_name(entity_name)
            occ2 = str(
                grid_serialized.get(f"{day_idx}|{veh_id}|{seat2_key}", "")
            ).strip()
            if occ2.lower() == norm_d.lower():
                return veh_id, seat2_key
            return veh_id, base_shf
        occ1 = str(
            grid_serialized.get(f"{day_idx}|{veh_id}|{base_shf}", OPEN_SHIFT_LABEL)
        ).strip()
        occ2 = str(
            grid_serialized.get(f"{day_idx}|{veh_id}|{seat2_key}", OPEN_SHIFT_LABEL)
        ).strip()
        if not _is_open_or_unassigned_cell(occ1) and _is_open_or_unassigned_cell(occ2):
            return veh_id, seat2_key
        return veh_id, base_shf

    return veh_id, norm_shf_initial


async def _assert_no_same_day_double_booking_db(
    session: AsyncSession,
    day_idx: int,
    driver_name: str,
    *,
    ignore_slots: set[tuple[int, str, str]] | None = None,
) -> None:
    """Raises `SwapConflictError` if `driver_name` already holds another assignment on `day_idx`."""
    if is_open_shift_entity(driver_name) or _is_pto_or_time_off_entity(driver_name):
        return
    norm_driver = normalize_driver_name(driver_name)
    ignored = ignore_slots or set()
    existing_rows = (
        (
            await session.execute(
                select(AssignmentRecordORM)
                .where(
                    and_(
                        AssignmentRecordORM.day_idx == day_idx,
                        func.lower(AssignmentRecordORM.driver) == norm_driver.lower(),
                    )
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    for row in existing_rows:
        slot = (int(row.day_idx), str(row.vehicle), str(row.shift))
        if slot not in ignored:
            raise SwapConflictError(
                f"Driver '{norm_driver}' is already scheduled on day {day_idx} "
                f"(Van {row.vehicle} {row.shift}); same-day double-booking is not allowed."
            )


async def _assert_slot_occupant_db(
    session: AsyncSession,
    day_idx: int,
    vehicle_id: str,
    raw_shift: str,
    expected_entity: str,
    grid_serialized: dict[str, str],
    *,
    allow_called_out: bool = True,
) -> None:
    """
    Verifies the current occupant of `(day_idx, vehicle_id, raw_shift)` matches `expected_entity`
    (either an open/unassigned slot or the expected driver) under row lock.
    """
    existing_orm = (
        (
            await session.execute(
                select(AssignmentRecordORM)
                .where(
                    and_(
                        AssignmentRecordORM.day_idx == day_idx,
                        AssignmentRecordORM.vehicle == vehicle_id,
                        AssignmentRecordORM.shift == raw_shift,
                    )
                )
                .with_for_update()
            )
        )
        .scalars()
        .first()
    )
    cell_key = f"{day_idx}|{vehicle_id}|{raw_shift}"
    cur_grid = str(grid_serialized.get(cell_key, "")).strip()

    if is_open_shift_entity(expected_entity):
        if existing_orm is not None:
            raise SwapConflictError(
                f"Slot day {day_idx} Van {vehicle_id} ({raw_shift}) is already occupied by "
                f"'{existing_orm.driver}' and is no longer open."
            )
        if not allow_called_out and _is_called_out_cell(cur_grid):
            raise SwapConflictError(
                f"Slot day {day_idx} Van {vehicle_id} ({raw_shift}) is marked '{cur_grid}' "
                "and must be vacated to OPEN before pickup."
            )
        if cur_grid and not (
            is_open_shift_entity(cur_grid)
            or _is_open_or_unassigned_cell(cur_grid)
            or (allow_called_out and _is_called_out_cell(cur_grid))
        ):
            raise SwapConflictError(
                f"Slot day {day_idx} Van {vehicle_id} ({raw_shift}) is currently '{cur_grid}' "
                "and is not open."
            )
        return

    norm_expected = normalize_driver_name(expected_entity)
    actual_driver = (
        normalize_driver_name(existing_orm.driver)
        if existing_orm is not None
        else (
            normalize_driver_name(cur_grid)
            if _occupant_matches_driver(cur_grid, norm_expected)
            else ""
        )
    )
    if not actual_driver or actual_driver.lower() != norm_expected.lower():
        shown_actual = (
            existing_orm.driver if existing_orm is not None else (cur_grid or "OPEN")
        )
        raise SwapConflictError(
            f"Slot day {day_idx} Van {vehicle_id} ({raw_shift}) is occupied by '{shown_actual}', "
            f"expected '{norm_expected}'."
        )


async def _set_slot_occupant_in_db(
    session: AsyncSession,
    day_idx: int,
    vehicle_id: str,
    raw_shift: str,
    new_occupant: str,
    day_labels_map: dict[int, tuple[int, int, str, str]],
    grid_serialized: dict[str, str],
    *,
    ignore_conflict_slots: set[tuple[int, str, str]] | None = None,
) -> None:
    """
    Updates a single `(day_idx, vehicle_id, raw_shift)` slot in `assignment_records`
    and `grid_serialized`. Rejects same-day double-bookings with `SwapConflictError`
    rather than silently deleting a driver's other shift.
    """
    if not vehicle_id:
        return

    cell_key = f"{day_idx}|{vehicle_id}|{raw_shift}"
    existing_stmt = (
        select(AssignmentRecordORM)
        .where(
            and_(
                AssignmentRecordORM.day_idx == day_idx,
                AssignmentRecordORM.vehicle == vehicle_id,
                AssignmentRecordORM.shift == raw_shift,
            )
        )
        .with_for_update()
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
        ignored = set(ignore_conflict_slots or set())
        ignored.add((day_idx, vehicle_id, raw_shift))
        await _assert_no_same_day_double_booking_db(
            session,
            day_idx,
            norm_driver,
            ignore_slots=ignored,
        )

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


async def _load_roster_drivers_from_db(session: AsyncSession) -> list[DriverProfile]:
    """Loads the authoritative active driver roster from PostgreSQL with 2-person and fill-in flags hydrated."""
    if DriverProfileORM is None:
        return []
    d_stmt = (
        select(DriverProfileORM)
        .options(
            selectinload(DriverProfileORM.available_weekday_rows),
            selectinload(DriverProfileORM.unavailable_day_rows),
            selectinload(DriverProfileORM.preferred_vehicle_rows),
        )
        .order_by(DriverProfileORM.roster_order, DriverProfileORM.name)
        .execution_options(populate_existing=True)
    )
    d_rows = (await session.execute(d_stmt)).scalars().all()
    email_wrapper = await _load_json_meta_row_fresh(session, EMAIL_SETTINGS_META_ID)
    qual_map: dict[str, bool] = (
        {
            str(k): bool(v)
            for k, v in email_wrapper["driver_two_person_qualified"].items()
        }
        if isinstance(email_wrapper, dict)
        and isinstance(email_wrapper.get("driver_two_person_qualified"), dict)
        else {}
    )
    fill_in_map: dict[str, bool] = (
        {str(k): bool(v) for k, v in email_wrapper["driver_fill_in"].items()}
        if isinstance(email_wrapper, dict)
        and isinstance(email_wrapper.get("driver_fill_in"), dict)
        else {}
    )
    roster: list[DriverProfile] = []
    for d_orm in d_rows:
        prof = d_orm.to_domain()
        prof.two_person_qualified = bool(qual_map.get(prof.name, False))
        prof.is_fill_in = bool(fill_in_map.get(prof.name, False))
        roster.append(prof)
    return roster


def _merge_roster_drivers_into_result(
    res: ScheduleResult,
    roster_drivers: list[DriverProfile],
) -> None:
    """Supplements a deserialized stacked block with any newly added active roster drivers."""
    if not roster_drivers:
        return
    existing_lower = {d.name.strip().lower() for d in res.driver_profiles}
    for drv in roster_drivers:
        key = drv.name.strip().lower()
        if key and key not in existing_lower:
            res.driver_profiles.append(deepcopy(drv))
            existing_lower.add(key)


async def _rebuild_driver_lookup_serialized(
    session: AsyncSession,
    horizon: int = 14,
    *,
    existing_driver_lookup: dict[str, list[str]] | None = None,
) -> dict[str, list[str]]:
    """
    Recomputes `driver_lookup_serialized` from live `assignment_records` while preserving
    called-out entries via `is_worked_driver_lookup_entry()`.
    """
    await session.flush()
    all_assignments = (
        (
            await session.execute(
                select(AssignmentRecordORM).order_by(AssignmentRecordORM.day_idx)
            )
        )
        .scalars()
        .all()
    )

    drivers_seen: set[str] = {a.driver for a in all_assignments} | set(
        DRIVER_EMAILS.keys()
    )
    if DriverProfileORM is not None:
        roster_names = (
            (await session.execute(select(DriverProfileORM.name))).scalars().all()
        )
        drivers_seen.update(str(name) for name in roster_names if name)

    driver_serialized: dict[str, list[str]] = {}
    for drv in drivers_seen:
        for t in range(horizon):
            driver_serialized[f"{drv}|{t}"] = ["OFF", "—"]

    for a in all_assignments:
        driver_serialized[f"{a.driver}|{int(a.day_idx)}"] = [a.shift, a.vehicle]

    if existing_driver_lookup:
        for k_str, prev_entry in existing_driver_lookup.items():
            if not isinstance(prev_entry, (list, tuple)) or len(prev_entry) < 2:
                continue
            prev_shf, prev_veh = str(prev_entry[0]), str(prev_entry[1])
            if not _is_called_out_label(prev_shf) or is_worked_driver_lookup_entry(
                prev_shf, prev_veh
            ):
                continue
            cur_entry = driver_serialized.get(k_str, ["OFF", "—"])
            if not is_worked_driver_lookup_entry(cur_entry):
                driver_serialized[k_str] = [prev_shf, prev_veh]

    return driver_serialized


async def _persist_active_schedule_metadata_in_db(
    session: AsyncSession,
    meta_orm: ActiveScheduleMetadataORM | None,
    grid_serialized: dict[str, str],
    driver_serialized: dict[str, list[str]],
) -> None:
    """Saves updated `grid_lookup_serialized` and `driver_lookup_serialized` onto `ActiveScheduleMetadataORM(id=1)`."""
    now_ts = datetime.now(UTC)
    if meta_orm is not None:
        meta_orm.grid_lookup_serialized = dict(grid_serialized)
        meta_orm.driver_lookup_serialized = dict(driver_serialized)
        meta_orm.saved_at = now_ts
        flag_modified(meta_orm, "grid_lookup_serialized")
        flag_modified(meta_orm, "driver_lookup_serialized")
        await session.execute(
            update(ActiveScheduleMetadataORM)
            .where(ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID)
            .values(
                grid_lookup_serialized=dict(grid_serialized),
                driver_lookup_serialized=dict(driver_serialized),
                saved_at=now_ts,
            )
        )
    else:
        session.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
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
    pto_days: list[int],
    revert: bool = False,
) -> None:
    """Updates `DriverProfileORM.unavailable_day_rows` when a Time-Off (PTO) request is approved or reverted."""
    if DriverProfileORM is None or DriverUnavailableDayORM is None or not pto_days:
        return
    norm_drv = normalize_driver_name(driver_name)
    drv_orm = (
        (
            await session.execute(
                select(DriverProfileORM)
                .options(selectinload(DriverProfileORM.unavailable_day_rows))
                .where(func.lower(DriverProfileORM.name) == norm_drv.lower())
                .with_for_update()
            )
        )
        .scalars()
        .first()
    )
    if drv_orm is None:
        return
    existing_rows_by_day: dict[int, DriverUnavailableDayORM] = {
        int(row.day_idx): row
        for row in (drv_orm.unavailable_day_rows or [])
        if int(row.day_idx) >= 0
    }
    current_days = set(existing_rows_by_day.keys())
    target_pto_days = {int(d) for d in pto_days if int(d) >= 0}
    updated_days = (
        sorted(current_days | target_pto_days)
        if not revert
        else sorted(current_days - target_pto_days)
    )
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
    *,
    meta_orm: ActiveScheduleMetadataORM | None = None,
) -> bool:
    """
    Applies a swap, 1-way giveaway, open-shift pickup, or Time-Off (PTO) request to the
    primary schedule under `SELECT ... FOR UPDATE` row locks.
    Enforces `weekOf == primary_week_of`, verifies slot occupants before mutating/vacating,
    and rejects same-day double-bookings.
    """
    await _assert_swap_matches_primary_cycle(session, swap_req)
    day_labels = await _resolve_cycle_day_metadata(session)
    horizon = len(day_labels)
    day_labels_map = {d[0]: d for d in day_labels}
    _, _, db_crew_sizes = await _load_email_and_crew_snapshot_from_db(session)

    if meta_orm is None:
        meta_orm = (
            (
                await session.execute(
                    select(ActiveScheduleMetadataORM)
                    .where(ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .first()
        )
    grid_serialized: dict[str, str] = (
        dict(meta_orm.grid_lookup_serialized)
        if (meta_orm and meta_orm.grid_lookup_serialized)
        else {}
    )
    existing_drv_lookup: dict[str, list[str]] = (
        dict(meta_orm.driver_lookup_serialized)
        if (meta_orm and meta_orm.driver_lookup_serialized)
        else {}
    )

    live_rows = (
        (await session.execute(select(AssignmentRecordORM).with_for_update()))
        .scalars()
        .all()
    )
    for r in live_rows:
        grid_serialized[f"{int(r.day_idx)}|{r.vehicle}|{r.shift}"] = r.driver

    # 1. Time-Off / PTO / Drop-Shift requests (structured metadata ONLY — never note regexes)
    if _is_pto_or_time_off_entity(swap_req) or _is_pto_or_time_off_entity(
        swap_req.driver1
    ):
        pto_days, vacated_map = _extract_pto_days_and_slots(swap_req)
        if not pto_days:
            fallback_d1 = (
                int(swap_req.driver1DayIdx)
                if swap_req.driver1DayIdx is not None
                else _resolve_single_day_idx_from_text(
                    swap_req.driver1Day, day_labels=day_labels
                )
            )
            fallback_d2 = (
                int(swap_req.driver2DayIdx)
                if swap_req.driver2DayIdx is not None
                else _resolve_single_day_idx_from_text(
                    swap_req.driver2Day, day_labels=day_labels
                )
            )
            pto_days = sorted(
                {
                    int(idx)
                    for idx in (fallback_d1, fallback_d2)
                    if idx is not None and 0 <= int(idx) < horizon
                }
            )
        target_drv_raw = (
            swap_req.driver2
            if _is_pto_or_time_off_entity(swap_req.driver1)
            else swap_req.driver1
        )
        norm_d1 = normalize_driver_name(target_drv_raw)

        for d_idx in pto_days:
            # Verify occupant matches `norm_d1` BEFORE vacating any structured vacated_slots entry
            if d_idx in vacated_map:
                shf_v, veh_v = vacated_map[d_idx]
                norm_shf_v = _normalize_shift_preserving_seat(shf_v)
                cell_key = f"{int(d_idx)}|{veh_v}|{norm_shf_v}"
                slot_row = (
                    (
                        await session.execute(
                            select(AssignmentRecordORM)
                            .where(
                                and_(
                                    AssignmentRecordORM.day_idx == int(d_idx),
                                    AssignmentRecordORM.vehicle == veh_v,
                                    AssignmentRecordORM.shift == norm_shf_v,
                                )
                            )
                            .with_for_update()
                        )
                    )
                    .scalars()
                    .first()
                )
                row_matches = slot_row is not None and _occupant_matches_driver(
                    slot_row.driver, norm_d1
                )
                grid_matches = _occupant_matches_driver(
                    grid_serialized.get(cell_key), norm_d1
                )
                if row_matches or (slot_row is None and grid_matches):
                    await _set_slot_occupant_in_db(
                        session=session,
                        day_idx=int(d_idx),
                        vehicle_id=veh_v,
                        raw_shift=norm_shf_v,
                        new_occupant=OPEN_SHIFTS_KEY,
                        day_labels_map=day_labels_map,
                        grid_serialized=grid_serialized,
                    )
                else:
                    logger.warning(
                        "Skipping PTO vacate on day %s Van %s (%s): occupant does not match %s.",
                        d_idx,
                        veh_v,
                        norm_shf_v,
                        norm_d1,
                    )

            # Delete ALL live AssignmentRecordORM rows belonging strictly to `norm_d1` on `d_idx`
            drv_rows = (
                (
                    await session.execute(
                        select(AssignmentRecordORM)
                        .where(
                            and_(
                                AssignmentRecordORM.day_idx == int(d_idx),
                                func.lower(AssignmentRecordORM.driver)
                                == norm_d1.lower(),
                            )
                        )
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            for r_orm in drv_rows:
                grid_serialized[f"{int(d_idx)}|{r_orm.vehicle}|{r_orm.shift}"] = (
                    OPEN_SHIFT_LABEL
                )
                await session.delete(r_orm)

            # Clear any matching cells in `grid_serialized` belonging strictly to `norm_d1` on `d_idx`
            for k_str, occ_val in list(grid_serialized.items()):
                parts = str(k_str).split("|")
                if (
                    len(parts) == 3
                    and parts[0].strip().lstrip("-").isdigit()
                    and int(parts[0]) == int(d_idx)
                    and _occupant_matches_driver(occ_val, norm_d1)
                ):
                    grid_serialized[k_str] = OPEN_SHIFT_LABEL

        await _update_driver_unavailable_days_in_db(
            session, norm_d1, pto_days, revert=False
        )
        driver_serialized = await _rebuild_driver_lookup_serialized(
            session, horizon=horizon, existing_driver_lookup=existing_drv_lookup
        )
        await _persist_active_schedule_metadata_in_db(
            session, meta_orm, grid_serialized, driver_serialized
        )
        return True

    d1_veh = (swap_req.driver1Vehicle or "").strip()
    d2_veh = (swap_req.driver2Vehicle or "").strip()

    resolved_d1_idx = (
        int(swap_req.driver1DayIdx)
        if swap_req.driver1DayIdx is not None
        else _resolve_single_day_idx_from_text(
            swap_req.driver1Day, day_labels=day_labels
        )
    )
    resolved_d2_idx = (
        int(swap_req.driver2DayIdx)
        if swap_req.driver2DayIdx is not None
        else _resolve_single_day_idx_from_text(
            swap_req.driver2Day, day_labels=day_labels
        )
    )

    is_pickup_mode = swap_req.request_kind == "pickup" or (
        swap_req.request_kind is None
        and (
            swap_req.openShiftRequestMode == "pickup"
            or (
                resolved_d1_idx is None
                and is_open_shift_entity(swap_req.driver2)
                and resolved_d2_idx is not None
            )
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
            vehicle_crew_sizes=db_crew_sizes,
        )
        await _assert_slot_occupant_db(
            session,
            day1,
            resolved_v1,
            d1_exact_shift,
            swap_req.driver1,
            grid_serialized,
        )
        await _assert_no_same_day_double_booking_db(session, day1, swap_req.driver2)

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
            vehicle_crew_sizes=db_crew_sizes,
        )
        await _assert_slot_occupant_db(
            session,
            target_day,
            resolved_v2,
            d2_exact_shift,
            OPEN_SHIFTS_KEY,
            grid_serialized,
            allow_called_out=False,
        )
        await _assert_no_same_day_double_booking_db(
            session, target_day, swap_req.driver1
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
            vehicle_crew_sizes=db_crew_sizes,
        )
        resolved_v2, d2_exact_shift = await _resolve_slot_vehicle_and_shift_db(
            session,
            day2,
            swap_req.driver2Shift,
            swap_req.driver2,
            d2_veh,
            grid_serialized,
            meta_orm,
            vehicle_crew_sizes=db_crew_sizes,
        )
        slot1 = (day1, resolved_v1, d1_exact_shift)
        slot2 = (day2, resolved_v2, d2_exact_shift)

        await _assert_slot_occupant_db(
            session,
            day1,
            resolved_v1,
            d1_exact_shift,
            swap_req.driver1,
            grid_serialized,
        )
        if not _is_pto_or_time_off_entity(swap_req.driver2):
            await _assert_slot_occupant_db(
                session,
                day2,
                resolved_v2,
                d2_exact_shift,
                swap_req.driver2,
                grid_serialized,
            )

        # Reject same-day double-bookings (allowing same-day exchange of slot1 <-> slot2)
        await _assert_no_same_day_double_booking_db(
            session, day2, swap_req.driver1, ignore_slots={slot1, slot2}
        )
        await _assert_no_same_day_double_booking_db(
            session, day1, swap_req.driver2, ignore_slots={slot1, slot2}
        )

        swap_req.driver1Vehicle = resolved_v1
        swap_req.driver2Vehicle = resolved_v2

        new_occupant_slot1 = (
            OPEN_SHIFTS_KEY
            if is_open_shift_entity(swap_req.driver2)
            else swap_req.driver2
        )
        new_occupant_slot2 = (
            OPEN_SHIFTS_KEY
            if is_open_shift_entity(swap_req.driver1)
            else swap_req.driver1
        )

        await _set_slot_occupant_in_db(
            session=session,
            day_idx=day1,
            vehicle_id=resolved_v1,
            raw_shift=d1_exact_shift,
            new_occupant=new_occupant_slot1,
            day_labels_map=day_labels_map,
            grid_serialized=grid_serialized,
            ignore_conflict_slots={slot1, slot2},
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
                ignore_conflict_slots={slot1, slot2},
            )
    else:
        return False

    driver_serialized = await _rebuild_driver_lookup_serialized(
        session, horizon=horizon, existing_driver_lookup=existing_drv_lookup
    )
    await _persist_active_schedule_metadata_in_db(
        session, meta_orm, grid_serialized, driver_serialized
    )
    return True


async def revert_swap_from_schedule_db(
    session: AsyncSession,
    swap_req: SwapRequest,
    *,
    meta_orm: ActiveScheduleMetadataORM | None = None,
) -> bool:
    """
    Reverses a previously approved swap, 1-way shift giveaway, open-shift pickup, or
    Time-Off (PTO) request on the primary schedule. Enforces `weekOf == primary_week_of`,
    occupant integrity, and same-day double-booking guards (`D-008`).
    """
    await _assert_swap_matches_primary_cycle(session, swap_req)
    day_labels = await _resolve_cycle_day_metadata(session)
    horizon = len(day_labels)
    day_labels_map = {d[0]: d for d in day_labels}
    _, _, db_crew_sizes = await _load_email_and_crew_snapshot_from_db(session)

    if meta_orm is None:
        meta_orm = (
            (
                await session.execute(
                    select(ActiveScheduleMetadataORM)
                    .where(ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .first()
        )
    grid_serialized: dict[str, str] = (
        dict(meta_orm.grid_lookup_serialized)
        if (meta_orm and meta_orm.grid_lookup_serialized)
        else {}
    )
    existing_drv_lookup: dict[str, list[str]] = (
        dict(meta_orm.driver_lookup_serialized)
        if (meta_orm and meta_orm.driver_lookup_serialized)
        else {}
    )
    live_rows = (
        (await session.execute(select(AssignmentRecordORM).with_for_update()))
        .scalars()
        .all()
    )
    for r in live_rows:
        grid_serialized[f"{int(r.day_idx)}|{r.vehicle}|{r.shift}"] = r.driver

    if _is_pto_or_time_off_entity(swap_req) or _is_pto_or_time_off_entity(
        swap_req.driver1
    ):
        pto_days, vacated_map = _extract_pto_days_and_slots(swap_req)
        if not pto_days:
            fallback_d1 = (
                int(swap_req.driver1DayIdx)
                if swap_req.driver1DayIdx is not None
                else _resolve_single_day_idx_from_text(
                    swap_req.driver1Day, day_labels=day_labels
                )
            )
            fallback_d2 = (
                int(swap_req.driver2DayIdx)
                if swap_req.driver2DayIdx is not None
                else _resolve_single_day_idx_from_text(
                    swap_req.driver2Day, day_labels=day_labels
                )
            )
            pto_days = sorted(
                {
                    int(idx)
                    for idx in (fallback_d1, fallback_d2)
                    if idx is not None and 0 <= int(idx) < horizon
                }
            )
        target_drv_raw = (
            swap_req.driver2
            if _is_pto_or_time_off_entity(swap_req.driver1)
            else swap_req.driver1
        )
        norm_d1 = normalize_driver_name(target_drv_raw)
        # Validate all vacated slots before mutating any row (occupant + double-booking guards)
        for d_idx in pto_days:
            if d_idx in vacated_map:
                shf_v, veh_v = vacated_map[d_idx]
                norm_shf_v = _normalize_shift_preserving_seat(shf_v)
                await _assert_slot_occupant_db(
                    session,
                    int(d_idx),
                    veh_v,
                    norm_shf_v,
                    OPEN_SHIFTS_KEY,
                    grid_serialized,
                )
                await _assert_no_same_day_double_booking_db(
                    session, int(d_idx), norm_d1
                )

        for d_idx in pto_days:
            if d_idx in vacated_map:
                shf_v, veh_v = vacated_map[d_idx]
                norm_shf_v = _normalize_shift_preserving_seat(shf_v)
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
            session, horizon=horizon, existing_driver_lookup=existing_drv_lookup
        )
        await _persist_active_schedule_metadata_in_db(
            session, meta_orm, grid_serialized, driver_serialized
        )
        return True

    d1_veh = (swap_req.driver1Vehicle or "").strip()
    d2_veh = (swap_req.driver2Vehicle or "").strip()

    resolved_d1_idx = (
        int(swap_req.driver1DayIdx)
        if swap_req.driver1DayIdx is not None
        else _resolve_single_day_idx_from_text(
            swap_req.driver1Day, day_labels=day_labels
        )
    )
    resolved_d2_idx = (
        int(swap_req.driver2DayIdx)
        if swap_req.driver2DayIdx is not None
        else _resolve_single_day_idx_from_text(
            swap_req.driver2Day, day_labels=day_labels
        )
    )

    is_pickup_mode = swap_req.request_kind == "pickup" or (
        swap_req.request_kind is None
        and (
            swap_req.openShiftRequestMode == "pickup"
            or (
                resolved_d1_idx is None
                and is_open_shift_entity(swap_req.driver2)
                and resolved_d2_idx is not None
            )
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
            vehicle_crew_sizes=db_crew_sizes,
        )
        slot1 = (day1, resolved_v1, d1_exact_shift)
        # Giveaway revert: slot1 must still belong to driver2 and restoring driver1 must not double-book
        await _assert_slot_occupant_db(
            session,
            day1,
            resolved_v1,
            d1_exact_shift,
            swap_req.driver2,
            grid_serialized,
        )
        await _assert_no_same_day_double_booking_db(
            session, day1, swap_req.driver1, ignore_slots={slot1}
        )
        await _set_slot_occupant_in_db(
            session=session,
            day_idx=day1,
            vehicle_id=resolved_v1,
            raw_shift=d1_exact_shift,
            new_occupant=swap_req.driver1,
            day_labels_map=day_labels_map,
            grid_serialized=grid_serialized,
            ignore_conflict_slots={slot1},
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
            vehicle_crew_sizes=db_crew_sizes,
        )
        # Pickup revert: slot2 must still belong to driver1 before vacating back to OPEN
        await _assert_slot_occupant_db(
            session,
            target_day,
            resolved_v2,
            d2_exact_shift,
            swap_req.driver1,
            grid_serialized,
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
            vehicle_crew_sizes=db_crew_sizes,
        )
        resolved_v2, d2_exact_shift = await _resolve_slot_vehicle_and_shift_db(
            session,
            day2,
            swap_req.driver2Shift,
            swap_req.driver1,
            d2_veh,
            grid_serialized,
            meta_orm,
            vehicle_crew_sizes=db_crew_sizes,
        )
        slot1 = (day1, resolved_v1, d1_exact_shift)
        slot2 = (day2, resolved_v2, d2_exact_shift)

        expected_current_slot1 = (
            OPEN_SHIFTS_KEY
            if is_open_shift_entity(swap_req.driver2)
            else swap_req.driver2
        )
        expected_current_slot2 = (
            OPEN_SHIFTS_KEY
            if is_open_shift_entity(swap_req.driver1)
            else swap_req.driver1
        )
        orig_slot1 = (
            OPEN_SHIFTS_KEY
            if is_open_shift_entity(swap_req.driver1)
            else swap_req.driver1
        )
        orig_slot2 = (
            OPEN_SHIFTS_KEY
            if is_open_shift_entity(swap_req.driver2)
            else swap_req.driver2
        )

        # Verify current occupants match the post-approval state before reverting
        await _assert_slot_occupant_db(
            session,
            day1,
            resolved_v1,
            d1_exact_shift,
            expected_current_slot1,
            grid_serialized,
        )
        if not _is_pto_or_time_off_entity(swap_req.driver2):
            await _assert_slot_occupant_db(
                session,
                day2,
                resolved_v2,
                d2_exact_shift,
                expected_current_slot2,
                grid_serialized,
            )

        # Reject same-day double-bookings when restoring original occupants
        await _assert_no_same_day_double_booking_db(
            session, day1, orig_slot1, ignore_slots={slot1, slot2}
        )
        if not _is_pto_or_time_off_entity(swap_req.driver2):
            await _assert_no_same_day_double_booking_db(
                session, day2, orig_slot2, ignore_slots={slot1, slot2}
            )

        await _set_slot_occupant_in_db(
            session=session,
            day_idx=day1,
            vehicle_id=resolved_v1,
            raw_shift=d1_exact_shift,
            new_occupant=orig_slot1,
            day_labels_map=day_labels_map,
            grid_serialized=grid_serialized,
            ignore_conflict_slots={slot1, slot2},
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
                ignore_conflict_slots={slot1, slot2},
            )
    else:
        return False

    driver_serialized = await _rebuild_driver_lookup_serialized(
        session, horizon=horizon, existing_driver_lookup=existing_drv_lookup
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
    preferred_id: str | None = None,
    exclude_ids: set[str] | None = None,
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


@dataclass
class _LiveBlockSnapshot:
    """Authoritative locked snapshot of a live published Primary or Stacked schedule block."""

    block_id: str
    is_primary: bool
    week1_start: date
    cycle_length_days: int
    day_labels: list[tuple[int, int, str, str]]
    day_iso_by_idx: dict[int, str]
    iso_to_day_idx: dict[str, int]
    grid: dict[tuple[int, str, str], str]
    fleet: list[VehicleSpec]
    stacked_idx: int | None = None
    raw_stacked_dict: dict[str, Any] | None = None
    driver_profiles: list[DriverProfile] = field(default_factory=list)


@dataclass(frozen=True)
class _PickupValidationContext:
    """Authoritative DB roster, 2-crew qualification, PTO, and archive streak context for pickups."""

    roster_drivers: tuple[DriverProfile, ...] = ()
    driver_two_person_qualified: Mapping[str, bool] = field(default_factory=dict)
    approved_pto_iso_dates: frozenset[str] = frozenset()
    archive_blocks_for_streak: tuple[tuple[str, str, ScheduleResult, bool], ...] = ()


@dataclass(frozen=True)
class _ValidatedSwapSlots:
    """Resolved & validated slot coordinates for a swap, giveaway, pickup, or time-off request."""

    request_kind: Literal["swap", "giveaway", "pickup", "time_off"]
    d1_norm: str
    d2_norm: str
    d1_day_idx: int | None
    d1_vehicle: str
    d1_shift: str
    d2_day_idx: int | None
    d2_vehicle: str
    d2_shift: str
    pto_days: tuple[int, ...] = ()
    vacated_slots: tuple[tuple[int, str, str], ...] = ()


async def _lock_and_load_live_blocks(
    session: AsyncSession,
    *,
    lock_assignments: bool = True,
) -> tuple[
    ActiveScheduleMetadataORM | None,
    ActiveScheduleMetadataORM | None,
    list[dict[str, Any]],
    list[_LiveBlockSnapshot],
]:
    """
    Acquires `SELECT ... FOR UPDATE` locks in strict canonical `D-008` ascending order
    (`ActiveScheduleMetadataORM(1)` -> `ActiveScheduleMetadataORM(3)`) with
    `populate_existing=True` and returns `(primary_meta, stacked_meta, raw_stacked_blocks, live_blocks)`.

    Any stacked mirror entry whose `week1_start` matches the live Primary block is omitted
    from `live_blocks` (Primary `id=1` is authoritative for that cycle) while kept in
    `raw_stacked_blocks` for post-mutation mirror synchronization.
    """
    primary_meta = (
        (
            await session.execute(
                select(ActiveScheduleMetadataORM)
                .where(ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .first()
    )
    primary_cd_orm = (
        (
            await session.execute(
                select(CycleDateConfigORM)
                .where(CycleDateConfigORM.id == 1)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .first()
    )

    live_blocks: list[_LiveBlockSnapshot] = []
    primary_block_id: str | None = None
    if (
        primary_meta is not None
        and primary_cd_orm is not None
        and primary_cd_orm.week1_start is not None
    ):
        primary_block_id = primary_cd_orm.week1_start.isoformat()
        p_len = int(primary_cd_orm.cycle_length_days)
        p_day_labels = generate_day_labels(primary_cd_orm.week1_start, p_len)
        p_grid: dict[tuple[int, str, str], str] = {}
        for k_str, val in (primary_meta.grid_lookup_serialized or {}).items():
            parts = str(k_str).split("|")
            if len(parts) == 3 and parts[0].strip().lstrip("-").isdigit():
                p_grid[(int(parts[0]), parts[1].strip(), parts[2].strip())] = str(
                    val or ""
                ).strip()
        assign_stmt = select(AssignmentRecordORM).execution_options(
            populate_existing=True
        )
        if lock_assignments:
            assign_stmt = assign_stmt.with_for_update()
        live_rows = (await session.execute(assign_stmt)).scalars().all()
        for r in live_rows:
            p_grid[(int(r.day_idx), str(r.vehicle).strip(), str(r.shift).strip())] = (
                str(r.driver or "").strip()
            )
        v_rows = (
            (
                await session.execute(
                    select(VehicleSpecORM)
                    .order_by(VehicleSpecORM.display_order, VehicleSpecORM.vehicle_id)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        p_fleet = [v.to_domain() for v in v_rows]
        live_blocks.append(
            _LiveBlockSnapshot(
                block_id=primary_block_id,
                is_primary=True,
                week1_start=primary_cd_orm.week1_start,
                cycle_length_days=p_len,
                day_labels=p_day_labels,
                day_iso_by_idx={d[0]: d[3] for d in p_day_labels},
                iso_to_day_idx={d[3]: d[0] for d in p_day_labels},
                grid=p_grid,
                fleet=p_fleet,
            )
        )

    stacked_meta = (
        (
            await session.execute(
                select(ActiveScheduleMetadataORM)
                .where(ActiveScheduleMetadataORM.id == STACKED_BLOCKS_META_ID)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .first()
    )
    stacked_wrapper = _decode_meta_payload(stacked_meta)
    raw_blocks: list[dict[str, Any]] = (
        [b for b in stacked_wrapper.get("blocks", []) if isinstance(b, dict)]
        if isinstance(stacked_wrapper, dict)
        and isinstance(stacked_wrapper.get("blocks"), list)
        else []
    )

    for idx, b in enumerate(raw_blocks):
        b_week_of = str(
            b.get("block_id") or (b.get("cycle_dates") or {}).get("week1_start") or ""
        ).strip()
        if not b_week_of:
            continue
        if primary_block_id is not None and b_week_of == primary_block_id:
            continue
        res = _deserialize_schedule_result(b, include_grid_former_drivers=True)
        b_day_labels = list(res.cycle_dates.day_labels)
        live_blocks.append(
            _LiveBlockSnapshot(
                block_id=b_week_of,
                is_primary=False,
                week1_start=res.cycle_dates.week1_start,
                cycle_length_days=int(res.cycle_dates.cycle_length_days),
                day_labels=b_day_labels,
                day_iso_by_idx={d[0]: d[3] for d in b_day_labels},
                iso_to_day_idx={d[3]: d[0] for d in b_day_labels},
                grid=dict(res.grid_lookup),
                fleet=list(res.fleet),
                stacked_idx=idx,
                raw_stacked_dict=b,
                driver_profiles=list(res.driver_profiles),
            )
        )

    return primary_meta, stacked_meta, raw_blocks, live_blocks


def _resolve_block_vehicle_crew_size(
    block: _LiveBlockSnapshot,
    vehicle_id: str,
    *,
    db_crew_sizes: Mapping[str, int] | None = None,
) -> int:
    """Resolves effective crew size (`1` or `2`) for `vehicle_id` on `block`."""
    matched_v = next((v for v in block.fleet if v.vehicle_id == vehicle_id), None)
    if block.is_primary:
        if db_crew_sizes and vehicle_id in db_crew_sizes:
            return _normalize_crew_size(db_crew_sizes[vehicle_id])
        return _get_vehicle_crew_size(matched_v) if matched_v is not None else 1
    if matched_v is not None:
        return _get_vehicle_crew_size(matched_v)
    if db_crew_sizes and vehicle_id in db_crew_sizes:
        return _normalize_crew_size(db_crew_sizes[vehicle_id])
    return 1


async def _load_pickup_validation_context_db(
    session: AsyncSession,
    driver_name: str,
    target_block: _LiveBlockSnapshot,
    live_blocks: Sequence[_LiveBlockSnapshot],
) -> _PickupValidationContext:
    """
    Loads unlocked roster, 2-person qualification (`id=5`), approved `time_off` PTO dates,
    and adjacent archived cycle snapshots (`id=4`) strictly AFTER `Meta(1) -> Meta(3)` locks
    (preserving `D-008` ascending lock order).
    """
    norm_drv = normalize_driver_name(driver_name)
    norm_low = norm_drv.strip().lower()

    # 1. Roster drivers + id=5 qualification map (fresh read bypassing identity-map cache)
    roster_drivers = await _load_roster_drivers_from_db(session)
    email_wrapper = await _load_json_meta_row_fresh(session, EMAIL_SETTINGS_META_ID)
    qual_map: dict[str, bool] = (
        {
            str(k): bool(v)
            for k, v in email_wrapper["driver_two_person_qualified"].items()
            if k
        }
        if isinstance(email_wrapper, dict)
        and isinstance(email_wrapper.get("driver_two_person_qualified"), dict)
        else {}
    )

    # 2. Approved `time_off` SwapRequest ISO dates covering `norm_drv`
    approved_pto_isos: set[str] = set()
    approved_rows = (
        (
            await session.execute(
                select(SwapRequest)
                .where(SwapRequest.status == "Approved")
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    block_by_id = {blk.block_id: blk for blk in live_blocks}
    primary_blk = next((blk for blk in live_blocks if blk.is_primary), None)
    for row in approved_rows:
        if not (
            _is_pto_or_time_off_entity(row) or _is_pto_or_time_off_entity(row.driver1)
        ):
            continue
        target_drv = (
            row.driver2 if _is_pto_or_time_off_entity(row.driver1) else row.driver1
        )
        if normalize_driver_name(target_drv).strip().lower() != norm_low:
            continue
        pto_days, _ = _extract_pto_days_and_slots(row)
        row_week_str = str(row.weekOf or "").strip()
        row_blk = (
            _find_live_block(live_blocks, row_week_str) if row_week_str else primary_blk
        )
        if not pto_days:
            fb1 = (
                int(row.driver1DayIdx)
                if row.driver1DayIdx is not None
                else (
                    _resolve_single_day_idx_from_text(
                        row.driver1Day, day_labels=row_blk.day_labels
                    )
                    if row_blk is not None
                    else None
                )
            )
            fb2 = (
                int(row.driver2DayIdx)
                if row.driver2DayIdx is not None
                else (
                    _resolve_single_day_idx_from_text(
                        row.driver2Day, day_labels=row_blk.day_labels
                    )
                    if row_blk is not None
                    else None
                )
            )
            pto_days = sorted(
                {int(idx) for idx in (fb1, fb2) if idx is not None and int(idx) >= 0}
            )
        if not pto_days:
            continue
        wk_start: date | None
        try:
            wk_start = date.fromisoformat(row_week_str[:10])
        except ValueError:
            wk_start = row_blk.week1_start if row_blk is not None else None
        if wk_start is None:
            continue
        for p_day in pto_days:
            approved_pto_isos.add((wk_start + timedelta(days=int(p_day))).isoformat())

    # 3. Adjacent archived cycle snapshots (`ARCHIVE_SNAPSHOTS_META_ID`, id=4) for cross-cycle streaks
    archive_blocks: list[tuple[str, str, ScheduleResult, bool]] = []
    archive_wrapper = await _load_json_meta_row_fresh(
        session, ARCHIVE_SNAPSHOTS_META_ID
    )
    if isinstance(archive_wrapper, Mapping):
        nested = archive_wrapper.get("snapshots")
        entries: Mapping[str, Any] = (
            nested if isinstance(nested, Mapping) else archive_wrapper
        )
        live_ids = set(block_by_id.keys())
        win_start = target_block.week1_start - timedelta(
            days=MAX_CONSECUTIVE_DAYS_LIMIT
        )
        win_end = target_block.week1_start + timedelta(
            days=target_block.cycle_length_days + MAX_CONSECUTIVE_DAYS_LIMIT
        )
        for snap in entries.values():
            if not isinstance(snap, Mapping):
                continue
            cd_raw = snap.get("cycle_dates")
            if not isinstance(cd_raw, Mapping):
                continue
            raw_start = str(cd_raw.get("week1_start") or "").strip()[:10]
            try:
                snap_start = date.fromisoformat(raw_start)
            except ValueError:
                continue
            snap_id = snap_start.isoformat()
            if snap_id in live_ids:
                continue
            try:
                snap_len = int(cd_raw.get("cycle_length_days", 14) or 14)
                snap_end = snap_start + timedelta(days=max(0, snap_len - 1))
                if snap_end < win_start or snap_start > win_end:
                    continue
                snap_res = _deserialize_schedule_result(
                    dict(snap), include_grid_former_drivers=True
                )
            except (ValueError, TypeError, KeyError) as exc:
                logger.warning(
                    "Corrupt archive snapshot %s during pickup streak validation: %s",
                    snap_id,
                    exc,
                )
                raise SwapConflictError(
                    "Unable to validate cross-cycle work streak because an adjacent "
                    f"archived schedule ({snap_id}) is corrupt or unreadable."
                ) from exc
            archive_blocks.append((snap_id, f"Archive {snap_id}", snap_res, False))

    return _PickupValidationContext(
        roster_drivers=tuple(roster_drivers),
        driver_two_person_qualified=qual_map,
        approved_pto_iso_dates=frozenset(approved_pto_isos),
        archive_blocks_for_streak=tuple(archive_blocks),
    )


def _build_streak_schedule_result_for_live_block(
    blk: _LiveBlockSnapshot,
    driver_name: str,
) -> ScheduleResult:
    """Builds a minimal `ScheduleResult` for `blk` whose `driver_lookup` reflects live worked grid cells."""
    norm_drv = normalize_driver_name(driver_name)
    drv_lookup: dict[tuple[str, int], tuple[str, str]] = {}
    for (t_k, v_k, s_k), occ_k in blk.grid.items():
        if _occupant_matches_driver(occ_k, norm_drv):
            drv_lookup[(norm_drv, int(t_k))] = (s_k, v_k)
    return ScheduleResult(
        status="LIVE",
        objective_value=0.0,
        solve_time_seconds=0.0,
        fleet=list(blk.fleet),
        driver_profiles=list(blk.driver_profiles),
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(
            week1_start=blk.week1_start, cycle_length_days=blk.cycle_length_days
        ),
        assignments=[],
        grid_lookup=dict(blk.grid),
        driver_lookup=drv_lookup,
        config=SolverConfig(),
    )


def _find_live_block(
    live_blocks: Sequence[_LiveBlockSnapshot],
    week_of: str | None,
) -> _LiveBlockSnapshot | None:
    clean_week = str(week_of or "").strip()
    if not clean_week:
        return None
    for blk in live_blocks:
        if blk.block_id == clean_week:
            return blk
    return None


def _resolve_slot_on_block(
    block: _LiveBlockSnapshot,
    day_idx: int,
    shift_label_str: str | None,
    entity_name: str,
    explicit_vehicle: str,
    *,
    db_crew_sizes: Mapping[str, int] | None = None,
) -> tuple[str, str]:
    """
    Resolves `(vehicle_id, exact_shift_key)` against a locked `_LiveBlockSnapshot`
    without ignoring an explicitly supplied `explicit_vehicle` or shift label.
    """
    base_shf, explicit_seat = _parse_shift_and_seat(shift_label_str)
    has_explicit_seat = bool(
        re.search(r"seat\s*[12]", str(shift_label_str or ""), flags=re.IGNORECASE)
    )
    veh_id = (explicit_vehicle or "").strip()

    if not veh_id:
        if not is_open_shift_entity(entity_name) and not _is_pto_or_time_off_entity(
            entity_name
        ):
            norm_d = normalize_driver_name(entity_name)
            for (t_k, v_k, s_k), occ_k in block.grid.items():
                if (
                    t_k == day_idx
                    and normalize_raw_shift(s_k) == base_shf
                    and _occupant_matches_driver(occ_k, norm_d)
                ):
                    return v_k, _normalize_shift_preserving_seat(s_k)
        else:
            for v_spec in block.fleet:
                if v_spec.is_active_on_day(day_idx):
                    c_size = (
                        _normalize_crew_size(db_crew_sizes[v_spec.vehicle_id])
                        if (db_crew_sizes and v_spec.vehicle_id in db_crew_sizes)
                        else _get_vehicle_crew_size(v_spec)
                    )
                    cand_keys = (
                        [base_shf, f"{base_shf}{SEAT_2_SUFFIX}"]
                        if c_size == 2
                        else [base_shf]
                    )
                    for ck in cand_keys:
                        occ = block.grid.get(
                            (day_idx, v_spec.vehicle_id, ck), OPEN_SHIFT_LABEL
                        )
                        if is_open_shift_entity(occ) or _is_open_or_unassigned_cell(
                            occ
                        ):
                            return v_spec.vehicle_id, ck
            for (t_k, v_k, s_k), occ_k in block.grid.items():
                if (
                    t_k == day_idx
                    and normalize_raw_shift(s_k) == base_shf
                    and (
                        is_open_shift_entity(occ_k)
                        or _is_open_or_unassigned_cell(occ_k)
                    )
                ):
                    return v_k, _normalize_shift_preserving_seat(s_k)

        fallback_veh = next(
            (v.vehicle_id for v in block.fleet if v.is_active_on_day(day_idx)), None
        )
        if fallback_veh is None and block.fleet:
            fallback_veh = block.fleet[0].vehicle_id
        if fallback_veh is None:
            fallback_veh = next((v for (_, v, _) in block.grid if str(v).strip()), None)
        if fallback_veh is None:
            raise SwapConflictError(
                "Cannot resolve vehicle for shift slot: no vehicles exist in the live fleet."
            )
        veh_id = fallback_veh

    c_size = _resolve_block_vehicle_crew_size(
        block, veh_id, db_crew_sizes=db_crew_sizes
    )

    seat2_key = f"{base_shf}{SEAT_2_SUFFIX}"
    has_seat2_in_grid = (day_idx, veh_id, seat2_key) in block.grid
    if c_size == 2 or has_seat2_in_grid:
        if has_explicit_seat:
            return veh_id, _shift_key_for_seat(base_shf, explicit_seat)
        if not is_open_shift_entity(entity_name) and not _is_pto_or_time_off_entity(
            entity_name
        ):
            norm_d = normalize_driver_name(entity_name)
            occ2 = str(block.grid.get((day_idx, veh_id, seat2_key), "")).strip()
            if _occupant_matches_driver(occ2, norm_d):
                return veh_id, seat2_key
            return veh_id, base_shf
        occ1 = str(
            block.grid.get((day_idx, veh_id, base_shf), OPEN_SHIFT_LABEL)
        ).strip()
        occ2 = str(
            block.grid.get((day_idx, veh_id, seat2_key), OPEN_SHIFT_LABEL)
        ).strip()
        if not _is_open_or_unassigned_cell(occ1) and _is_open_or_unassigned_cell(occ2):
            return veh_id, seat2_key
        return veh_id, base_shf

    return veh_id, _normalize_shift_preserving_seat(shift_label_str)


def _assert_no_cross_block_double_booking(
    live_blocks: Sequence[_LiveBlockSnapshot],
    target_iso_date: str,
    driver_name: str,
    *,
    ignore_block_slots: set[tuple[str, int, str, str]] | None = None,
) -> None:
    """
    Raises `SwapConflictError` if `driver_name` already holds any worked shift on
    calendar date `target_iso_date` across ANY live published block (`Primary` + `Stacked`),
    excluding slots explicitly vacated by the same exchange (`ignore_block_slots`).
    """
    if is_open_shift_entity(driver_name) or _is_pto_or_time_off_entity(driver_name):
        return
    norm_d = normalize_driver_name(driver_name)
    ignored = ignore_block_slots or set()
    for blk in live_blocks:
        blk_day_idx = blk.iso_to_day_idx.get(target_iso_date)
        if blk_day_idx is None:
            continue
        for (t_k, v_k, s_k), occ_k in blk.grid.items():
            if t_k != blk_day_idx:
                continue
            if (blk.block_id, t_k, v_k, s_k) in ignored:
                continue
            if _occupant_matches_driver(occ_k, norm_d):
                raise SwapConflictError(
                    f"Driver '{norm_d}' is already scheduled on {target_iso_date} "
                    f"(block {blk.block_id}, Van {v_k} {s_k}); same-day double-booking is not allowed."
                )


def _classify_request_kind(
    *,
    request_kind: str | None,
    open_shift_mode: str | None,
    d1: str,
    d2: str,
    d1_day_idx: int | None,
    d2_day_idx: int | None,
) -> Literal["swap", "giveaway", "pickup", "time_off"]:
    if (
        request_kind == "time_off"
        or _is_pto_or_time_off_entity(d2)
        or _is_pto_or_time_off_entity(d1)
    ):
        return "time_off"
    if request_kind == "pickup" or (
        request_kind is None
        and (
            open_shift_mode == "pickup"
            or (
                d1_day_idx is None
                and is_open_shift_entity(d2)
                and d2_day_idx is not None
            )
        )
    ):
        return "pickup"
    if request_kind == "giveaway" or (
        request_kind is None
        and (
            open_shift_mode == "giveaway"
            or (
                d1_day_idx is not None
                and d2_day_idx is None
                and not is_open_shift_entity(d2)
                and not _is_pto_or_time_off_entity(d2)
            )
        )
    ):
        return "giveaway"
    return "swap"


def _validate_swap_for_live_blocks(
    *,
    request_kind: Literal["swap", "giveaway", "pickup", "time_off"],
    d1_raw: str,
    d2_raw: str,
    d1_day_idx: int | None,
    d1_day_text: str | None,
    d1_shift: str | None,
    d1_veh: str | None,
    d2_day_idx: int | None,
    d2_day_text: str | None,
    d2_shift: str | None,
    d2_veh: str | None,
    pto_day_indices: Sequence[int] | None,
    vacated_slots: Sequence[Mapping[str, Any]] | None,
    target_block: _LiveBlockSnapshot,
    live_blocks: Sequence[_LiveBlockSnapshot],
    effective_today: date,
    db_crew_sizes: Mapping[str, int] | None = None,
    pickup_ctx: _PickupValidationContext | None = None,
    action_label: str = "submit",
) -> _ValidatedSwapSlots:
    """
    Validates every date (`>= effective_today`), horizon bound, slot occupant, self/same-slot
    prohibition, and cross-block same-day double-booking across all live published blocks.
    """
    today_iso = effective_today.isoformat()

    def _require_non_past_day(day_idx: int, label: str) -> str:
        if not (0 <= day_idx < target_block.cycle_length_days):
            raise SwapConflictError(
                f"{label} day index {day_idx} is outside the valid cycle horizon "
                f"(0..{target_block.cycle_length_days - 1})."
            )
        iso_dt = target_block.day_iso_by_idx[day_idx]
        if iso_dt < today_iso:
            raise SwapConflictError(
                f"Cannot {action_label} request for past date {iso_dt} "
                f"(today is {today_iso})."
            )
        return iso_dt

    if request_kind == "time_off":
        target_drv_raw = d2_raw if _is_pto_or_time_off_entity(d1_raw) else d1_raw
        d1_norm = normalize_driver_name(target_drv_raw)
        raw_days: list[int]
        if pto_day_indices is not None:
            raw_days = [int(d) for d in pto_day_indices]
        else:
            fb1 = (
                int(d1_day_idx)
                if d1_day_idx is not None
                else _resolve_single_day_idx_from_text(
                    d1_day_text, day_labels=target_block.day_labels
                )
            )
            fb2 = (
                int(d2_day_idx)
                if d2_day_idx is not None
                else _resolve_single_day_idx_from_text(
                    d2_day_text, day_labels=target_block.day_labels
                )
            )
            raw_days = [int(idx) for idx in (fb1, fb2) if idx is not None]
        if not raw_days:
            raise SwapConflictError(
                "Time-off request requires at least one valid day index."
            )
        for d_idx in raw_days:
            _require_non_past_day(d_idx, "Time-off")

        validated_vacated: list[tuple[int, str, str]] = []
        for entry in vacated_slots or ():
            if not isinstance(entry, Mapping):
                raise SwapConflictError("Invalid vacated_slots entry.")
            raw_vs_day = entry.get("day_idx")
            vs_veh = str(entry.get("vehicle") or "").strip()
            vs_shf = str(entry.get("shift") or "").strip()
            if (
                raw_vs_day is None
                or isinstance(raw_vs_day, bool)
                or not vs_veh
                or not vs_shf
            ):
                raise SwapConflictError("Malformed vacated_slots entry.")
            vs_day_int = int(raw_vs_day)
            _require_non_past_day(vs_day_int, "Time-off vacated slot")
            norm_vs_shf = _normalize_shift_preserving_seat(vs_shf)
            _assert_slot_occupant_grid(
                target_block.grid, (vs_day_int, vs_veh, norm_vs_shf), d1_norm
            )
            validated_vacated.append((vs_day_int, vs_veh, norm_vs_shf))

        sorted_days = tuple(sorted(set(raw_days)))
        return _ValidatedSwapSlots(
            request_kind="time_off",
            d1_norm=d1_norm,
            d2_norm=TIME_OFF_PARTNER_KEY,
            d1_day_idx=sorted_days[0],
            d1_vehicle="",
            d1_shift="Time Off",
            d2_day_idx=sorted_days[-1],
            d2_vehicle="",
            d2_shift="PTO / Unavailability",
            pto_days=sorted_days,
            vacated_slots=tuple(sorted(set(validated_vacated))),
        )

    if request_kind == "giveaway":
        d1_norm = normalize_driver_name(d1_raw)
        d2_norm = normalize_driver_name(d2_raw)
        if d1_norm.lower() == d2_norm.lower():
            raise SwapConflictError(
                "Cannot give away a shift to yourself (driver1 and driver2 are identical)."
            )
        if is_open_shift_entity(d1_norm) or is_open_shift_entity(d2_norm):
            raise SwapConflictError(
                "Shift giveaway requires two distinct drivers (not OPEN SHIFTS)."
            )
        day1 = (
            int(d1_day_idx)
            if d1_day_idx is not None
            else _resolve_single_day_idx_from_text(
                d1_day_text, day_labels=target_block.day_labels
            )
        )
        if day1 is None:
            raise SwapConflictError("Shift giveaway requires a valid driver1DayIdx.")
        d1_iso = _require_non_past_day(day1, "Giveaway")
        v1, s1 = _resolve_slot_on_block(
            target_block,
            day1,
            d1_shift,
            d1_norm,
            (d1_veh or d2_veh or "").strip(),
            db_crew_sizes=db_crew_sizes,
        )
        _assert_slot_occupant_grid(target_block.grid, (day1, v1, s1), d1_norm)
        _assert_no_cross_block_double_booking(live_blocks, d1_iso, d2_norm)
        return _ValidatedSwapSlots(
            request_kind="giveaway",
            d1_norm=d1_norm,
            d2_norm=d2_norm,
            d1_day_idx=day1,
            d1_vehicle=v1,
            d1_shift=s1,
            d2_day_idx=None,
            d2_vehicle=v1,
            d2_shift="",
        )

    if request_kind == "pickup":
        d1_norm = normalize_driver_name(d1_raw)
        d1_low = d1_norm.strip().lower()
        day2 = (
            int(d2_day_idx)
            if d2_day_idx is not None
            else _resolve_single_day_idx_from_text(
                d2_day_text, day_labels=target_block.day_labels
            )
        )
        if day2 is None:
            raise SwapConflictError("Open-shift pickup requires a valid driver2DayIdx.")
        d2_iso = _require_non_past_day(day2, "Pickup")
        v2, s2 = _resolve_slot_on_block(
            target_block,
            day2,
            d2_shift,
            OPEN_SHIFTS_KEY,
            (d2_veh or "").strip(),
            db_crew_sizes=db_crew_sizes,
        )

        # Gap D: Strict active-vehicle, grounded-vehicle, shift-window, and Seat-2 binding
        if target_block.fleet:
            matched_v = next(
                (v for v in target_block.fleet if v.vehicle_id == v2), None
            )
            if matched_v is None:
                raise SwapConflictError(
                    f"Vehicle '{v2}' does not exist in the active fleet for cycle '{target_block.block_id}'."
                )
            if not matched_v.is_active_on_day(day2):
                raise SwapConflictError(
                    f"Vehicle '{v2}' is grounded or inactive on day {day2} ({d2_iso}) and cannot be picked up."
                )
            if (
                matched_v.shifts_per_day == 1
                and normalize_raw_shift(s2) == "Afternoon"
                and (day2, v2, s2) not in target_block.grid
            ):
                raise SwapConflictError(
                    f"Vehicle '{v2}' does not operate '{s2}' shifts on day {day2} ({d2_iso})."
                )
        elif (day2, v2, s2) not in target_block.grid:
            raise SwapConflictError(
                f"Slot day {day2} Van {v2} ({s2}) does not exist on schedule block '{target_block.block_id}'."
            )

        base_shf, _ = _parse_shift_and_seat(s2)
        seat2_key = f"{base_shf}{SEAT_2_SUFFIX}"
        c_size = _resolve_block_vehicle_crew_size(
            target_block, v2, db_crew_sizes=db_crew_sizes
        )
        has_seat2_in_grid = (day2, v2, seat2_key) in target_block.grid
        if s2.endswith(SEAT_2_SUFFIX) and c_size != 2 and not has_seat2_in_grid:
            raise SwapConflictError(
                f"Slot day {day2} Van {v2} ({s2}) is no longer an active 2-person crew Seat 2 slot "
                f"on cycle '{target_block.block_id}'."
            )

        # Gap D: Strict OPEN seat (CALLED OUT cells must be vacated to OPEN first per D-009)
        _assert_slot_occupant_grid(
            target_block.grid,
            (day2, v2, s2),
            OPEN_SHIFTS_KEY,
            allow_called_out=False,
        )

        # Gap D: Active roster membership (preserving bare fixtures where DriverProfileORM is empty)
        roster_prof: DriverProfile | None = None
        if pickup_ctx is not None and pickup_ctx.roster_drivers:
            roster_prof = next(
                (
                    d
                    for d in pickup_ctx.roster_drivers
                    if normalize_driver_name(d.name).strip().lower() == d1_low
                ),
                None,
            )
            if roster_prof is None:
                raise SwapConflictError(
                    f"Driver '{d1_norm}' is not on the active roster and cannot pick up open shifts."
                )
            if str(roster_prof.status or "").strip().lower() != "active":
                raise SwapConflictError(
                    f"Driver '{d1_norm}' is marked '{roster_prof.status}' (not Active) "
                    "and cannot pick up open shifts."
                )
        else:
            blk_prof_check = next(
                (
                    d
                    for d in target_block.driver_profiles
                    if normalize_driver_name(d.name).strip().lower() == d1_low
                ),
                None,
            )
            if (
                blk_prof_check is not None
                and str(blk_prof_check.status or "").strip().lower() != "active"
            ):
                raise SwapConflictError(
                    f"Driver '{d1_norm}' is marked '{blk_prof_check.status}' (not Active) "
                    "and cannot pick up open shifts."
                )

        # Gap A: 2-Crew qualification enforcement on server (Primary & Stacked)
        requires_two_person = (
            c_size == 2 or has_seat2_in_grid or s2.endswith(SEAT_2_SUFFIX)
        )
        if requires_two_person:
            is_qualified: bool | None = None
            if pickup_ctx is not None and pickup_ctx.driver_two_person_qualified:
                for q_k, q_v in pickup_ctx.driver_two_person_qualified.items():
                    if normalize_driver_name(q_k).strip().lower() == d1_low:
                        is_qualified = bool(q_v)
                        break
            if is_qualified is None and not target_block.is_primary:
                stk_prof = next(
                    (
                        d
                        for d in target_block.driver_profiles
                        if normalize_driver_name(d.name).strip().lower() == d1_low
                    ),
                    None,
                )
                if stk_prof is not None:
                    is_qualified = bool(stk_prof.two_person_qualified)
            if not bool(is_qualified):
                raise SwapConflictError(
                    f"Driver '{d1_norm}' is not 2-Person Qualified for 2-crew Van {v2} on {d2_iso}."
                )

        # Gap B: Approved PTO / specific-date blackout enforcement (never blocks normal available_weekdays off)
        blackout_isos: set[str] = set()
        if pickup_ctx is not None:
            blackout_isos.update(pickup_ctx.approved_pto_iso_dates)
        for blk in live_blocks:
            if blk.is_primary and roster_prof is not None:
                for u_day in roster_prof.unavailable_days:
                    u_iso = blk.day_iso_by_idx.get(int(u_day))
                    if u_iso:
                        blackout_isos.add(u_iso)
            elif not blk.is_primary:
                blk_prof = next(
                    (
                        d
                        for d in blk.driver_profiles
                        if normalize_driver_name(d.name).strip().lower() == d1_low
                    ),
                    None,
                )
                if blk_prof is not None:
                    for u_day in blk_prof.unavailable_days:
                        u_iso = blk.day_iso_by_idx.get(int(u_day))
                        if u_iso:
                            blackout_isos.add(u_iso)
        if d2_iso in blackout_isos:
            raise SwapConflictError(
                f"Driver '{d1_norm}' has approved PTO / specific-date blackout on {d2_iso} "
                "and cannot pick up this shift."
            )

        _assert_no_cross_block_double_booking(live_blocks, d2_iso, d1_norm)

        # Gap C: >6 consecutive working days safety cap across live blocks + preceding archived cycles (id=4)
        streak_blocks: list[tuple[str, str, ScheduleResult, bool]] = [
            (
                blk.block_id,
                f"Block {blk.block_id}",
                _build_streak_schedule_result_for_live_block(blk, d1_norm),
                blk.is_primary,
            )
            for blk in live_blocks
        ]
        if pickup_ctx is not None and pickup_ctx.archive_blocks_for_streak:
            streak_blocks.extend(pickup_ctx.archive_blocks_for_streak)
        _max_streak, over_streaks = _evaluate_driver_consecutive_streak(
            d1_norm,
            streak_blocks,
            target_block_week_of=target_block.block_id,
            extra_work_days_in_target=[day2],
        )
        for streak_start_iso, streak_end_iso in over_streaks:
            if streak_start_iso <= d2_iso <= streak_end_iso:
                streak_days = (
                    date.fromisoformat(streak_end_iso)
                    - date.fromisoformat(streak_start_iso)
                ).days + 1
                raise SwapConflictError(
                    f"Driver '{d1_norm}' picking up {d2_iso} would work {streak_days} consecutive days "
                    f"({streak_start_iso} to {streak_end_iso}), exceeding the "
                    f"{MAX_CONSECUTIVE_DAYS_LIMIT}-day consecutive limit."
                )

        return _ValidatedSwapSlots(
            request_kind="pickup",
            d1_norm=d1_norm,
            d2_norm=OPEN_SHIFTS_KEY,
            d1_day_idx=None,
            d1_vehicle="",
            d1_shift="",
            d2_day_idx=day2,
            d2_vehicle=v2,
            d2_shift=s2,
        )

    # request_kind == "swap"
    d1_norm = normalize_driver_name(d1_raw)
    d2_norm = normalize_driver_name(d2_raw)
    if d1_norm.lower() == d2_norm.lower():
        raise SwapConflictError(
            "Cannot swap shifts with the same driver (driver1 and driver2 are identical)."
        )
    day1 = (
        int(d1_day_idx)
        if d1_day_idx is not None
        else _resolve_single_day_idx_from_text(
            d1_day_text, day_labels=target_block.day_labels
        )
    )
    day2 = (
        int(d2_day_idx)
        if d2_day_idx is not None
        else _resolve_single_day_idx_from_text(
            d2_day_text, day_labels=target_block.day_labels
        )
    )
    if day1 is None or day2 is None:
        raise SwapConflictError(
            "Shift swap requires valid driver1DayIdx and driver2DayIdx."
        )
    d1_iso = _require_non_past_day(day1, "Swap slot 1")
    d2_iso = _require_non_past_day(day2, "Swap slot 2")
    v1, s1 = _resolve_slot_on_block(
        target_block,
        day1,
        d1_shift,
        d1_norm,
        (d1_veh or "").strip(),
        db_crew_sizes=db_crew_sizes,
    )
    v2, s2 = _resolve_slot_on_block(
        target_block,
        day2,
        d2_shift,
        d2_norm,
        (d2_veh or "").strip(),
        db_crew_sizes=db_crew_sizes,
    )
    if (day1, v1, _normalize_shift_preserving_seat(s1)) == (
        day2,
        v2,
        _normalize_shift_preserving_seat(s2),
    ):
        raise SwapConflictError(
            "Cannot swap a shift slot with itself (identical day, vehicle, and shift)."
        )
    _assert_slot_occupant_grid(target_block.grid, (day1, v1, s1), d1_norm)
    _assert_slot_occupant_grid(target_block.grid, (day2, v2, s2), d2_norm)
    vacating_pair = {
        (target_block.block_id, day1, v1, s1),
        (target_block.block_id, day2, v2, s2),
    }
    _assert_no_cross_block_double_booking(
        live_blocks, d2_iso, d1_norm, ignore_block_slots=vacating_pair
    )
    _assert_no_cross_block_double_booking(
        live_blocks, d1_iso, d2_norm, ignore_block_slots=vacating_pair
    )
    return _ValidatedSwapSlots(
        request_kind="swap",
        d1_norm=d1_norm,
        d2_norm=d2_norm,
        d1_day_idx=day1,
        d1_vehicle=v1,
        d1_shift=s1,
        d2_day_idx=day2,
        d2_vehicle=v2,
        d2_shift=s2,
    )


def _validate_revert_cross_block(
    swap_req: SwapRequest,
    target_block: _LiveBlockSnapshot,
    live_blocks: Sequence[_LiveBlockSnapshot],
    *,
    db_crew_sizes: Mapping[str, int] | None = None,
) -> None:
    """Checks cross-block same-day double-booking before reverting an Approved request."""
    kind = _classify_request_kind(
        request_kind=swap_req.request_kind,
        open_shift_mode=swap_req.openShiftRequestMode,
        d1=swap_req.driver1,
        d2=swap_req.driver2,
        d1_day_idx=swap_req.driver1DayIdx,
        d2_day_idx=swap_req.driver2DayIdx,
    )
    if kind == "time_off":
        pto_days, vacated_map = _extract_pto_days_and_slots(swap_req)
        target_drv = (
            swap_req.driver2
            if _is_pto_or_time_off_entity(swap_req.driver1)
            else swap_req.driver1
        )
        for d_idx in pto_days:
            if d_idx in vacated_map and d_idx in target_block.day_iso_by_idx:
                _assert_no_cross_block_double_booking(
                    live_blocks, target_block.day_iso_by_idx[d_idx], target_drv
                )
        return
    if kind == "giveaway":
        day1 = (
            int(swap_req.driver1DayIdx)
            if swap_req.driver1DayIdx is not None
            else _resolve_single_day_idx_from_text(
                swap_req.driver1Day, day_labels=target_block.day_labels
            )
        )
        if day1 is not None and day1 in target_block.day_iso_by_idx:
            v1, s1 = _resolve_slot_on_block(
                target_block,
                day1,
                swap_req.driver1Shift,
                swap_req.driver2,
                (swap_req.driver1Vehicle or swap_req.driver2Vehicle or "").strip(),
                db_crew_sizes=db_crew_sizes,
            )
            _assert_no_cross_block_double_booking(
                live_blocks,
                target_block.day_iso_by_idx[day1],
                swap_req.driver1,
                ignore_block_slots={(target_block.block_id, day1, v1, s1)},
            )
        return
    if kind == "swap":
        day1 = (
            int(swap_req.driver1DayIdx)
            if swap_req.driver1DayIdx is not None
            else _resolve_single_day_idx_from_text(
                swap_req.driver1Day, day_labels=target_block.day_labels
            )
        )
        day2 = (
            int(swap_req.driver2DayIdx)
            if swap_req.driver2DayIdx is not None
            else _resolve_single_day_idx_from_text(
                swap_req.driver2Day, day_labels=target_block.day_labels
            )
        )
        if (
            day1 is not None
            and day2 is not None
            and day1 in target_block.day_iso_by_idx
            and day2 in target_block.day_iso_by_idx
        ):
            v1, s1 = _resolve_slot_on_block(
                target_block,
                day1,
                swap_req.driver1Shift,
                swap_req.driver2,
                (swap_req.driver1Vehicle or "").strip(),
                db_crew_sizes=db_crew_sizes,
            )
            v2, s2 = _resolve_slot_on_block(
                target_block,
                day2,
                swap_req.driver2Shift,
                swap_req.driver1,
                (swap_req.driver2Vehicle or "").strip(),
                db_crew_sizes=db_crew_sizes,
            )
            pair = {
                (target_block.block_id, day1, v1, s1),
                (target_block.block_id, day2, v2, s2),
            }
            _assert_no_cross_block_double_booking(
                live_blocks,
                target_block.day_iso_by_idx[day1],
                swap_req.driver1,
                ignore_block_slots=pair,
            )
            _assert_no_cross_block_double_booking(
                live_blocks,
                target_block.day_iso_by_idx[day2],
                swap_req.driver2,
                ignore_block_slots=pair,
            )


def _swap_duplicate_signature_from_validated(
    week_of: str,
    v: _ValidatedSwapSlots,
) -> tuple[Any, ...]:
    if v.request_kind == "time_off":
        return (
            week_of,
            "time_off",
            v.d1_norm.lower(),
            TIME_OFF_PARTNER_KEY.lower(),
            v.pto_days,
            v.vacated_slots,
        )
    if v.request_kind == "pickup":
        return (
            week_of,
            "pickup",
            v.d1_norm.lower(),
            OPEN_SHIFTS_KEY.lower(),
            None,
            "",
            "",
            v.d2_day_idx,
            v.d2_vehicle.strip(),
            _normalize_shift_preserving_seat(v.d2_shift),
        )
    if v.request_kind == "giveaway":
        return (
            week_of,
            "giveaway",
            v.d1_norm.lower(),
            v.d2_norm.lower(),
            v.d1_day_idx,
            v.d1_vehicle.strip(),
            _normalize_shift_preserving_seat(v.d1_shift),
            None,
            "",
            "",
        )
    return (
        week_of,
        "swap",
        v.d1_norm.lower(),
        v.d2_norm.lower(),
        v.d1_day_idx,
        v.d1_vehicle.strip(),
        _normalize_shift_preserving_seat(v.d1_shift),
        v.d2_day_idx,
        v.d2_vehicle.strip(),
        _normalize_shift_preserving_seat(v.d2_shift),
    )


def _swap_duplicate_signature_from_orm(row: SwapRequest) -> tuple[Any, ...]:
    week_of = str(row.weekOf or "").strip()
    kind = _classify_request_kind(
        request_kind=row.request_kind,
        open_shift_mode=row.openShiftRequestMode,
        d1=row.driver1,
        d2=row.driver2,
        d1_day_idx=row.driver1DayIdx,
        d2_day_idx=row.driver2DayIdx,
    )
    if kind == "time_off":
        target_drv = (
            row.driver2 if _is_pto_or_time_off_entity(row.driver1) else row.driver1
        )
        pto_days_list, vac_map = _extract_pto_days_and_slots(row)
        if not pto_days_list and row.driver1DayIdx is not None:
            pto_days_list = [int(row.driver1DayIdx)]
        vac_tuples: list[tuple[int, str, str]] = []
        if isinstance(row.vacated_slots, list):
            for entry in row.vacated_slots:
                if isinstance(entry, Mapping) and entry.get("day_idx") is not None:
                    vac_tuples.append(
                        (
                            int(entry["day_idx"]),
                            str(entry.get("vehicle") or "").strip(),
                            _normalize_shift_preserving_seat(
                                str(entry.get("shift") or "")
                            ),
                        )
                    )
        else:
            for d_idx, (shf, veh) in vac_map.items():
                vac_tuples.append(
                    (
                        int(d_idx),
                        str(veh).strip(),
                        _normalize_shift_preserving_seat(shf),
                    )
                )
        return (
            week_of,
            "time_off",
            normalize_driver_name(target_drv).strip().lower(),
            TIME_OFF_PARTNER_KEY.lower(),
            tuple(sorted(set(pto_days_list))),
            tuple(sorted(set(vac_tuples))),
        )
    if kind == "pickup":
        return (
            week_of,
            "pickup",
            normalize_driver_name(row.driver1).strip().lower(),
            OPEN_SHIFTS_KEY.lower(),
            None,
            "",
            "",
            int(row.driver2DayIdx) if row.driver2DayIdx is not None else None,
            str(row.driver2Vehicle or "").strip(),
            _normalize_shift_preserving_seat(row.driver2Shift),
        )
    if kind == "giveaway":
        veh = str(row.driver1Vehicle or row.driver2Vehicle or "").strip()
        return (
            week_of,
            "giveaway",
            normalize_driver_name(row.driver1).strip().lower(),
            normalize_driver_name(row.driver2).strip().lower(),
            int(row.driver1DayIdx) if row.driver1DayIdx is not None else None,
            veh,
            _normalize_shift_preserving_seat(row.driver1Shift),
            None,
            "",
            "",
        )
    return (
        week_of,
        "swap",
        normalize_driver_name(row.driver1).strip().lower(),
        normalize_driver_name(row.driver2).strip().lower(),
        int(row.driver1DayIdx) if row.driver1DayIdx is not None else None,
        str(row.driver1Vehicle or "").strip(),
        _normalize_shift_preserving_seat(row.driver1Shift),
        int(row.driver2DayIdx) if row.driver2DayIdx is not None else None,
        str(row.driver2Vehicle or "").strip(),
        _normalize_shift_preserving_seat(row.driver2Shift),
    )


async def _assert_no_duplicate_pending_swap_db(
    session: AsyncSession,
    week_of: str,
    validated: _ValidatedSwapSlots,
) -> None:
    """
    Re-checks `swap_requests` (unlocked `SELECT` AFTER acquiring `Meta(1) -> Meta(3)` locks
    so concurrent submits serialize on block locks with zero AB-BA deadlock risk against
    approvals) and rejects matching `Pending` requests with `SwapConflictError`.
    """
    target_sig = _swap_duplicate_signature_from_validated(week_of, validated)
    existing_pending = (
        (
            await session.execute(
                select(SwapRequest).where(
                    and_(
                        SwapRequest.status == "Pending",
                        SwapRequest.weekOf == week_of,
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    for row in existing_pending:
        if _swap_duplicate_signature_from_orm(row) == target_sig:
            raise SwapConflictError(
                f"A duplicate pending {validated.request_kind} request ({row.id}) "
                f"already exists for cycle '{week_of}'."
            )


async def _apply_or_revert_on_stacked_blocks(
    session: AsyncSession,
    swap_orm: SwapRequest,
    raw_blocks: list[dict[str, Any]],
    matching_idx: int,
    *,
    stacked_meta: ActiveScheduleMetadataORM | None,
    revert: bool,
) -> None:
    """Applies or reverts `swap_orm` onto `raw_blocks[matching_idx]` and persists `Meta(3)`."""
    roster_drivers = await _load_roster_drivers_from_db(session)
    target_res = _deserialize_schedule_result(raw_blocks[matching_idx])
    _merge_roster_drivers_into_result(target_res, roster_drivers)
    updated_res = _apply_swap_or_revert_on_schedule_result(
        target_res, swap_orm, revert=revert
    )
    raw_blocks[matching_idx] = _serialize_schedule_result(
        updated_res,
        block_label=str(raw_blocks[matching_idx].get("block_label", "")),
        notes=str(raw_blocks[matching_idx].get("notes", "")),
    )
    save_kwargs: dict[str, Any] = {}
    if stacked_meta is not None:
        save_kwargs["existing_row"] = stacked_meta
    await _save_json_meta_row(
        session,
        STACKED_BLOCKS_META_ID,
        status_label=f"STACKED_BLOCKS ({len(raw_blocks)})",
        payload={"blocks": raw_blocks},
        **save_kwargs,
    )


async def submit_swap_request_db(
    payload: SwapRequestCreatePayload,
    session: AsyncSession,
    *,
    auth_context: AuthContext | None = None,
    current_passcode_version: int | None = None,
    current_pin_version: int | None = None,
    today: date | None = None,
) -> SwapMutationResult:
    """
    Submits a new shift swap, 1-way shift giveaway, open shift pickup, or PTO request.
    Enforces `require_driver_pin(..., allow_manager=True)`, fails closed on missing/archived
    blocks, locks `Meta(1) -> Meta(3)` in canonical `D-008` order, validates every date
    (`>= today`), slot ownership, cross-block double-booking, and duplicate `Pending` guard
    before inserting any `SwapRequest` row.
    """
    d1_norm = normalize_driver_name(payload.driver1)
    d2_norm = normalize_driver_name(payload.driver2)

    ctx = require_driver_pin(
        d1_norm,
        auth_context,
        current_passcode_version=current_passcode_version,
        current_pin_version=current_pin_version,
        allow_manager=True,
    )
    submitted_by_role = "manager" if ctx.is_manager else "driver"
    effective_status: Literal["Pending", "Approved", "Declined"] = (
        payload.status if ctx.is_manager else "Pending"
    )
    effective_today = today if today is not None else get_hub_today()

    # Caller supplies an already-initialized AsyncSession; do not touch the global engine here.
    await _enforce_db_version_rechecks(
        ctx,
        session,
        current_passcode_version=current_passcode_version,
        current_pin_version=current_pin_version,
    )

    # Acquire D-008 ascending row locks Meta(1) -> Meta(3) and load ALL live published blocks
    (
        primary_meta,
        stacked_meta,
        raw_blocks,
        live_blocks,
    ) = await _lock_and_load_live_blocks(session, lock_assignments=True)
    target_week_of = str(payload.weekOf or "").strip()
    target_block = _find_live_block(live_blocks, target_week_of)
    if target_block is None:
        raise LookupError(
            f"Schedule block '{target_week_of}' not found (missing, archived, or stale); "
            "cannot submit swap request."
        )

    _, _, db_crew_sizes = await _load_email_and_crew_snapshot_from_db(session)
    req_kind = _classify_request_kind(
        request_kind=payload.requestKind,
        open_shift_mode=payload.openShiftRequestMode,
        d1=d1_norm,
        d2=d2_norm,
        d1_day_idx=payload.driver1DayIdx,
        d2_day_idx=payload.driver2DayIdx,
    )
    pickup_ctx = (
        await _load_pickup_validation_context_db(
            session, d1_norm, target_block, live_blocks
        )
        if req_kind == "pickup"
        else None
    )
    validated = _validate_swap_for_live_blocks(
        request_kind=req_kind,
        d1_raw=d1_norm,
        d2_raw=d2_norm,
        d1_day_idx=payload.driver1DayIdx,
        d1_day_text=payload.driver1Day,
        d1_shift=payload.driver1Shift,
        d1_veh=payload.driver1Vehicle,
        d2_day_idx=payload.driver2DayIdx,
        d2_day_text=payload.driver2Day,
        d2_shift=payload.driver2Shift,
        d2_veh=payload.driver2Vehicle,
        pto_day_indices=payload.ptoDayIndices,
        vacated_slots=payload.vacatedSlots,
        target_block=target_block,
        live_blocks=live_blocks,
        effective_today=effective_today,
        db_crew_sizes=db_crew_sizes,
        pickup_ctx=pickup_ctx,
        action_label="submit",
    )
    await _assert_no_duplicate_pending_swap_db(session, target_week_of, validated)

    req_id = await _generate_next_swap_id(session, preferred_id=payload.id)
    submitted_at = (payload.submittedAt or "").strip() or _pacific_today_iso()
    day_labels_map = {d[0]: f"{d[2]} (W{d[1]})" for d in target_block.day_labels}

    d1_veh = (payload.driver1Vehicle or "").strip()
    d2_veh = (payload.driver2Vehicle or "").strip()

    db_open_mode = payload.openShiftRequestMode
    request_kind: str = validated.request_kind
    pto_day_indices: list[int] | None = (
        list(validated.pto_days) if validated.request_kind == "time_off" else None
    )
    vacated_slots: list[dict[str, Any]] | None = (
        [
            {"day_idx": vs_day, "shift": vs_shf, "vehicle": vs_veh}
            for vs_day, vs_veh, vs_shf in validated.vacated_slots
        ]
        if validated.request_kind == "time_off" and payload.vacatedSlots is not None
        else None
    )

    d1_day_idx: int | None
    d2_day_idx: int | None
    if validated.request_kind == "time_off":
        db_open_mode = "swap"
        d1_day_idx = validated.d1_day_idx
        d2_day_idx = validated.d2_day_idx
        d1_day_str = payload.driver1Day or day_labels_map.get(
            int(d1_day_idx or 0), f"Day {d1_day_idx}"
        )
        d2_day_str = payload.driver2Day or "Lock Requested Day(s) Off as PTO"
        d1_shift_str = payload.driver1Shift or "Time Off"
        d2_shift_str = payload.driver2Shift or "PTO / Unavailability"
        notes_final = payload.notes or ""
    elif validated.request_kind == "pickup":
        db_open_mode = "pickup"
        d1_day_idx = None
        d1_day_str = payload.driver1Day or "Pick Up Only (No Shift Given Up)"
        d1_shift_str = payload.driver1Shift or "Extra Shift Pickup"
        d1_veh = ""

        d2_day_idx = validated.d2_day_idx
        d2_veh = validated.d2_vehicle
        d2_day_str = payload.driver2Day or day_labels_map.get(
            int(d2_day_idx or 0), f"Day {d2_day_idx}"
        )
        d2_shift_str = payload.driver2Shift or validated.d2_shift or "Morning Shift"

        auto_note = (
            f"Open Shift Pickup: {validated.d1_norm} claiming OPEN"
            f"{f' Van {d2_veh}' if d2_veh else ''} on {d2_day_str} ({d2_shift_str})"
        )
        notes_final = (
            payload.notes
            if "open shift pickup" in (payload.notes or "").lower()
            else (f"{auto_note} • {payload.notes}" if payload.notes else auto_note)
        )
    elif validated.request_kind == "giveaway":
        db_open_mode = "giveaway"
        d1_day_idx = validated.d1_day_idx
        d2_day_idx = None
        d1_veh = validated.d1_vehicle
        d2_veh = validated.d1_vehicle
        d1_day_str = payload.driver1Day or day_labels_map.get(
            int(d1_day_idx or 0), f"Day {d1_day_idx}"
        )
        d1_shift_str = payload.driver1Shift or validated.d1_shift or "Morning Shift"
        d2_day_str = payload.driver2Day or f"Covers {d1_day_str}"
        d2_shift_str = payload.driver2Shift or f"Take Over {d1_shift_str}"

        auto_note = (
            f"Shift Giveaway: {validated.d1_norm} giving"
            f"{f' Van {d1_veh}' if d1_veh else ''} on {d1_day_str} ({d1_shift_str}) to {validated.d2_norm}"
        )
        notes_final = (
            payload.notes
            if "shift giveaway:" in (payload.notes or "").lower()
            else (f"{auto_note} • {payload.notes}" if payload.notes else auto_note)
        )
    else:
        db_open_mode = "swap"
        d1_day_idx = validated.d1_day_idx
        d2_day_idx = validated.d2_day_idx
        d1_veh = validated.d1_vehicle
        d2_veh = validated.d2_vehicle
        d1_day_str = payload.driver1Day or day_labels_map.get(
            int(d1_day_idx or 0), f"Day {d1_day_idx}"
        )
        d2_day_str = payload.driver2Day or day_labels_map.get(
            int(d2_day_idx or 0), f"Day {d2_day_idx}"
        )
        d1_shift_str = payload.driver1Shift or validated.d1_shift or "Morning Shift"
        d2_shift_str = payload.driver2Shift or validated.d2_shift or "Morning Shift"

        if d1_veh and d2_veh and "⇄" not in (payload.notes or ""):
            auto_note = f"Van {d1_veh} ({validated.d1_norm}) ⇄ Van {d2_veh} ({validated.d2_norm})"
            notes_final = (
                f"{auto_note} • {payload.notes}" if payload.notes else auto_note
            )
        else:
            notes_final = payload.notes or ""

    now_utc = datetime.now(UTC)
    swap_orm = SwapRequest(
        id=req_id,
        submittedAt=submitted_at,
        weekOf=target_week_of,
        driver1=validated.d1_norm,
        driver2=validated.d2_norm,
        driver1DayIdx=d1_day_idx,
        driver1Day=d1_day_str,
        driver1Shift=d1_shift_str,
        driver1Vehicle=d1_veh,
        driver2DayIdx=d2_day_idx,
        driver2Day=d2_day_str,
        driver2Shift=d2_shift_str,
        driver2Vehicle=d2_veh,
        openShiftRequestMode=db_open_mode,
        request_kind=request_kind,
        pto_day_indices=pto_day_indices,
        vacated_slots=vacated_slots,
        submitted_by_role=submitted_by_role,
        notes=notes_final,
        status=effective_status,
        updatedAt=now_utc,
    )

    bind = session.get_bind()
    dialect_name = bind.dialect.name if bind is not None else "postgresql"

    async def _apply_immediate_approval() -> bool:
        if target_block.is_primary:
            updated = await apply_swap_to_schedule_db(
                session, swap_orm, meta_orm=primary_meta
            )
            mirror_idx = next(
                (
                    idx
                    for idx, b in enumerate(raw_blocks)
                    if str(b.get("block_id", "")) == target_week_of
                    or str((b.get("cycle_dates") or {}).get("week1_start", ""))
                    == target_week_of
                ),
                None,
            )
            if updated and mirror_idx is not None:
                await _apply_or_revert_on_stacked_blocks(
                    session,
                    swap_orm,
                    raw_blocks,
                    mirror_idx,
                    stacked_meta=stacked_meta,
                    revert=False,
                )
            return updated
        assert target_block.stacked_idx is not None
        await _apply_or_revert_on_stacked_blocks(
            session,
            swap_orm,
            raw_blocks,
            target_block.stacked_idx,
            stacked_meta=stacked_meta,
            revert=False,
        )
        return True

    attempted_ids: set[str] = set()
    schedule_updated = False
    for attempt in range(3):
        if attempt > 0:
            swap_orm.id = await _generate_next_swap_id(
                session, exclude_ids=attempted_ids
            )
        attempted_ids.add(swap_orm.id)
        schedule_updated = False
        try:
            if dialect_name == "sqlite":
                session.add(swap_orm)
                if effective_status == "Approved":
                    schedule_updated = await _apply_immediate_approval()
                await session.flush()
            else:
                async with session.begin_nested():
                    session.add(swap_orm)
                    if effective_status == "Approved":
                        schedule_updated = await _apply_immediate_approval()
                    await session.flush()
            break
        except IntegrityError:
            if swap_orm in session:
                session.expunge(swap_orm)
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


def _validate_status_transition(
    swap_id: str,
    prev_status: str,
    new_status: str,
    *,
    allow_revert: bool = False,
) -> None:
    """Rejects duplicate and terminal (`Approved`/`Declined`) state transitions."""
    if prev_status == new_status:
        raise SwapConflictError(
            f"SwapRequest '{swap_id}' is already '{prev_status}' and cannot be re-processed."
        )
    if prev_status in ("Approved", "Declined"):
        if (
            allow_revert
            and prev_status == "Approved"
            and new_status in ("Pending", "Declined")
        ):
            return
        raise SwapConflictError(
            f"SwapRequest '{swap_id}' is already in terminal status '{prev_status}' "
            f"and cannot transition to '{new_status}'."
        )


async def _dispatch_status_email_off_loop(
    req_snapshot: SwapRequestResponse,
    new_status: str,
    *,
    driver_email_map: Mapping[str, str] | None = None,
    persisted_smtp_config: Mapping[str, Any] | None = None,
    ephemeral_smtp_password: str | None = None,
) -> dict[str, Any]:
    """
    Runs synchronous SMTP delivery post-commit in a worker thread off `_bg_loop`,
    passing explicit DB/caller email & SMTP snapshots so worker threads never touch
    `st.session_state`.
    """
    raw_result = await asyncio.to_thread(
        send_status_notification_email,
        req_snapshot,
        new_status,
        driver_email_map=driver_email_map,
        persisted_smtp_config=persisted_smtp_config,
        ephemeral_smtp_password=ephemeral_smtp_password,
        update_session_state=False,
    )
    return (
        dict(raw_result)
        if isinstance(raw_result, dict)
        else {"sent": False, "recipients": [], "error": None}
    )


async def update_swap_status_db(
    request_id: str,
    payload: SwapStatusUpdatePayload,
    session: AsyncSession,
    *,
    auth_context: AuthContext | None = None,
    allow_revert: bool = False,
    dispatch_email: bool = False,
    driver_email_map: Mapping[str, str] | None = None,
    persisted_smtp_config: Mapping[str, Any] | None = None,
    ephemeral_smtp_password: str | None = None,
    today: date | None = None,
) -> SwapMutationResult:
    """
    Updates a swap request's approval status in PostgreSQL under canonical `SELECT ... FOR UPDATE`
    locks (`SwapRequest` -> `Meta(1)` -> `Meta(3)`). Enforces `require_manager()`, freshly
    revalidates live block existence, target shift dates (`>= today`), slot occupancy, and
    cross-block same-day double-booking before mutating, allows `Pending -> Declined` on
    missing/archived blocks (`scheduleUpdated=False`), and flushes without prematurely
    committing the caller's `session`.
    """
    ctx = require_manager(auth_context)
    if dispatch_email and session.in_transaction():
        raise RuntimeError(
            "Cannot dispatch status email inside an uncommitted caller transaction; "
            "commit first or use _execute_swap_status_update()."
        )
    # Caller supplies an already-initialized AsyncSession; do not touch the global engine here.
    effective_today = today if today is not None else get_hub_today()

    clean_id = request_id.strip()
    swap_orm = (
        (
            await session.execute(
                select(SwapRequest)
                .where(SwapRequest.id == clean_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .first()
    )

    if swap_orm is None:
        if payload.request is None:
            raise LookupError(f"SwapRequest '{clean_id}' not found in database.")
        create_res = await submit_swap_request_db(
            payload.request.model_copy(update={"id": clean_id, "status": "Pending"}),
            session=session,
            auth_context=ctx,
            today=effective_today,
        )
        swap_orm = (
            (
                await session.execute(
                    select(SwapRequest)
                    .where(SwapRequest.id == create_res.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .first()
        )
        if swap_orm is None:
            raise LookupError(
                f"SwapRequest '{create_res.id}' not found after creation."
            )

    prev_status = swap_orm.status
    new_status = payload.status
    _validate_status_transition(
        swap_orm.id, prev_status, new_status, allow_revert=allow_revert
    )

    # Lock Meta(1) -> Meta(3) in strict D-008 ascending order and freshly re-read live blocks
    (
        primary_meta,
        stacked_meta,
        raw_blocks,
        live_blocks,
    ) = await _lock_and_load_live_blocks(session, lock_assignments=True)
    effective_week_of = str(swap_orm.weekOf or "").strip()
    target_block = _find_live_block(live_blocks, effective_week_of)

    is_revert = prev_status == "Approved" and new_status in ("Declined", "Pending")
    schedule_updated = False

    if new_status == "Approved":
        if target_block is None:
            raise LookupError(
                f"Schedule block '{effective_week_of}' not found (archived or removed); "
                f"cannot approve swap '{swap_orm.id}'."
            )
        _, _, db_crew_sizes = await _load_email_and_crew_snapshot_from_db(session)
        req_kind = _classify_request_kind(
            request_kind=swap_orm.request_kind,
            open_shift_mode=swap_orm.openShiftRequestMode,
            d1=swap_orm.driver1,
            d2=swap_orm.driver2,
            d1_day_idx=swap_orm.driver1DayIdx,
            d2_day_idx=swap_orm.driver2DayIdx,
        )
        pickup_ctx = (
            await _load_pickup_validation_context_db(
                session, swap_orm.driver1, target_block, live_blocks
            )
            if req_kind == "pickup"
            else None
        )
        _validate_swap_for_live_blocks(
            request_kind=req_kind,
            d1_raw=swap_orm.driver1,
            d2_raw=swap_orm.driver2,
            d1_day_idx=swap_orm.driver1DayIdx,
            d1_day_text=swap_orm.driver1Day,
            d1_shift=swap_orm.driver1Shift,
            d1_veh=swap_orm.driver1Vehicle,
            d2_day_idx=swap_orm.driver2DayIdx,
            d2_day_text=swap_orm.driver2Day,
            d2_shift=swap_orm.driver2Shift,
            d2_veh=swap_orm.driver2Vehicle,
            pto_day_indices=swap_orm.pto_day_indices,
            vacated_slots=swap_orm.vacated_slots,
            target_block=target_block,
            live_blocks=live_blocks,
            effective_today=effective_today,
            db_crew_sizes=db_crew_sizes,
            pickup_ctx=pickup_ctx,
            action_label="approve",
        )
        if target_block.is_primary:
            schedule_updated = await apply_swap_to_schedule_db(
                session, swap_orm, meta_orm=primary_meta
            )
            mirror_idx = next(
                (
                    idx
                    for idx, b in enumerate(raw_blocks)
                    if str(b.get("block_id", "")) == effective_week_of
                    or str((b.get("cycle_dates") or {}).get("week1_start", ""))
                    == effective_week_of
                ),
                None,
            )
            if schedule_updated and mirror_idx is not None:
                await _apply_or_revert_on_stacked_blocks(
                    session,
                    swap_orm,
                    raw_blocks,
                    mirror_idx,
                    stacked_meta=stacked_meta,
                    revert=False,
                )
        else:
            assert target_block.stacked_idx is not None
            await _apply_or_revert_on_stacked_blocks(
                session,
                swap_orm,
                raw_blocks,
                target_block.stacked_idx,
                stacked_meta=stacked_meta,
                revert=False,
            )
            schedule_updated = True
    elif is_revert:
        if target_block is None:
            raise LookupError(
                f"Schedule block '{effective_week_of}' not found (archived or removed); "
                f"cannot revert swap '{swap_orm.id}'."
            )
        _, _, db_crew_sizes = await _load_email_and_crew_snapshot_from_db(session)
        _validate_revert_cross_block(
            swap_orm, target_block, live_blocks, db_crew_sizes=db_crew_sizes
        )
        if target_block.is_primary:
            schedule_updated = await revert_swap_from_schedule_db(
                session, swap_orm, meta_orm=primary_meta
            )
            mirror_idx = next(
                (
                    idx
                    for idx, b in enumerate(raw_blocks)
                    if str(b.get("block_id", "")) == effective_week_of
                    or str((b.get("cycle_dates") or {}).get("week1_start", ""))
                    == effective_week_of
                ),
                None,
            )
            if schedule_updated and mirror_idx is not None:
                await _apply_or_revert_on_stacked_blocks(
                    session,
                    swap_orm,
                    raw_blocks,
                    mirror_idx,
                    stacked_meta=stacked_meta,
                    revert=True,
                )
        else:
            assert target_block.stacked_idx is not None
            await _apply_or_revert_on_stacked_blocks(
                session,
                swap_orm,
                raw_blocks,
                target_block.stacked_idx,
                stacked_meta=stacked_meta,
                revert=True,
            )
            schedule_updated = True
    # Else: Pending -> Declined is allowed even on missing/archived blocks (scheduleUpdated=False)

    swap_orm.status = new_status
    swap_orm.updatedAt = datetime.now(UTC)

    await session.flush()
    req_snapshot = SwapRequestResponse(**swap_orm.to_dict())

    email_result: dict[str, Any] = {"sent": False, "recipients": [], "error": None}
    if (
        dispatch_email
        and new_status in ("Approved", "Declined")
        and prev_status != new_status
    ):
        # Never perform SMTP network I/O or commit EmailDispatchLogORM while caller locks are open.
        if session.in_transaction():
            raise RuntimeError(
                "Cannot dispatch status email inside an uncommitted caller transaction; "
                "commit first or use _execute_swap_status_update()."
            )
        if driver_email_map is None or persisted_smtp_config is None:
            db_emails, db_smtp, _ = await _load_email_and_crew_snapshot_from_db(session)
            eff_emails: Mapping[str, str] = (
                driver_email_map if driver_email_map is not None else db_emails
            )
            eff_smtp: Mapping[str, Any] = (
                persisted_smtp_config if persisted_smtp_config is not None else db_smtp
            )
        else:
            eff_emails = driver_email_map
            eff_smtp = persisted_smtp_config
        email_result = await _dispatch_status_email_off_loop(
            req_snapshot,
            new_status,
            driver_email_map=eff_emails,
            persisted_smtp_config=eff_smtp,
            ephemeral_smtp_password=ephemeral_smtp_password,
        )

    raw_recipients = email_result.get("recipients")
    recipients_list = (
        [str(r) for r in raw_recipients]
        if isinstance(raw_recipients, (list, tuple))
        else []
    )
    raw_error = email_result.get("error")
    error_str = str(raw_error) if raw_error is not None else None

    return SwapMutationResult(
        success=True,
        id=req_snapshot.id,
        status=req_snapshot.status,
        scheduleUpdated=schedule_updated,
        emailSent=bool(email_result.get("sent", False)),
        recipients=recipients_list,
        emailError=error_str,
        request=req_snapshot,
    )


async def list_swap_requests_db(
    session: AsyncSession,
    status_filter: str | None = None,
    week_of: str | None = None,
    *,
    auth_context: AuthContext | None = None,
    current_passcode_version: int | None = None,
    current_pin_version: int | None = None,
) -> list[SwapRequestResponse]:
    """
    Queries `swap_requests` in PostgreSQL. Enforces `require_passcode()` plus fail-closed
    DB version re-checks (`passcode_version` and `pin_version` for PIN-verified drivers)
    and redacts other drivers' free-text `notes` when called by a non-manager Driver session.
    """
    ctx = require_passcode(
        auth_context, current_passcode_version=current_passcode_version
    )
    await init_db()
    await _enforce_db_version_rechecks(
        ctx,
        session,
        current_passcode_version=current_passcode_version,
        current_pin_version=current_pin_version,
    )
    stmt = select(SwapRequest).order_by(SwapRequest.submitted_at.desc())
    if status_filter and status_filter.upper() != "ALL":
        stmt = stmt.where(SwapRequest.status == status_filter)
    if week_of:
        stmt = stmt.where(SwapRequest.weekOf == week_of)

    rows = (await session.execute(stmt)).scalars().all()
    results: list[SwapRequestResponse] = []
    verified_drv_lower = (
        ctx.driver_name.strip().lower()
        if (ctx.driver_pin_verified and ctx.driver_name)
        else None
    )
    for row in rows:
        data = row.to_dict()
        if not ctx.is_manager:
            d1_low = normalize_driver_name(str(data.get("driver1", ""))).strip().lower()
            d2_low = normalize_driver_name(str(data.get("driver2", ""))).strip().lower()
            is_own_request = bool(
                verified_drv_lower and verified_drv_lower in (d1_low, d2_low)
            )
            if not is_own_request:
                data["notes"] = ""
        results.append(SwapRequestResponse(**data))
    return results


# ==============================================================================
# 5. REFACTORED BLUEPRINT WRAPPERS & SESSION HELPERS
# ==============================================================================


async def _execute_swap_submit(
    payload: SwapRequestCreatePayload,
    *,
    auth_context: AuthContext | None = None,
    current_passcode_version: int | None = None,
    current_pin_version: int | None = None,
    today: date | None = None,
) -> SwapMutationResult:
    """Submits a new shift swap, giveaway, or open-shift pickup inside a managed `AsyncSession`."""
    await init_db()
    async with get_db_session() as session:
        res = await submit_swap_request_db(
            payload,
            session,
            auth_context=auth_context,
            current_passcode_version=current_passcode_version,
            current_pin_version=current_pin_version,
            today=today,
        )
        await session.commit()
        return res


def _resolve_slot_veh_and_shift_key(
    grid_mut: dict[tuple[int, str, str], str],
    fleet: list[VehicleSpec],
    day_idx: int,
    shift_label_str: str | None,
    ent_name: str,
    explicit_v: str,
) -> tuple[str, str]:
    """
    Resolves `(vehicle_id, exact_shift_key)` for a swap or open-shift pickup on `day_idx`,
    preserving `'Morning'` vs `'Morning (Seat 2)'`.
    """
    base_shf, explicit_seat = _parse_shift_and_seat(shift_label_str)
    has_explicit_seat = bool(
        re.search(r"seat\s*[12]", str(shift_label_str or ""), flags=re.IGNORECASE)
    )

    veh_id = explicit_v.strip()
    if not veh_id:
        if not is_open_shift_entity(ent_name) and not _is_pto_or_time_off_entity(
            ent_name
        ):
            norm_d = normalize_driver_name(ent_name)
            for (t, v, s), occ in grid_mut.items():
                if (
                    t == day_idx
                    and normalize_raw_shift(s) == base_shf
                    and _occupant_matches_driver(occ, norm_d)
                ):
                    return v, _normalize_shift_preserving_seat(s)
        for v_spec in fleet:
            if v_spec.is_active_on_day(day_idx):
                c_size = _get_vehicle_crew_size(v_spec)
                cand_keys = (
                    [base_shf, f"{base_shf}{SEAT_2_SUFFIX}"]
                    if c_size == 2
                    else [base_shf]
                )
                for ck in cand_keys:
                    occ = grid_mut.get(
                        (day_idx, v_spec.vehicle_id, ck), OPEN_SHIFT_LABEL
                    )
                    if is_open_shift_entity(occ) or _is_open_or_unassigned_cell(occ):
                        return v_spec.vehicle_id, ck
        fallback_veh = next(
            (v.vehicle_id for v in fleet if v.is_active_on_day(day_idx)), None
        )
        if fallback_veh is None and fleet:
            fallback_veh = fleet[0].vehicle_id
        if fallback_veh is None:
            fallback_veh = next((v for (_, v, _) in grid_mut if str(v).strip()), None)
        if fallback_veh is None:
            raise ValueError(
                "Cannot resolve fallback vehicle: no vehicles exist in the live fleet."
            )
        veh_id = fallback_veh

    matched_v = next((v for v in fleet if v.vehicle_id == veh_id), None)
    c_size = _get_vehicle_crew_size(matched_v) if matched_v is not None else 1
    if c_size == 2 or (day_idx, veh_id, f"{base_shf}{SEAT_2_SUFFIX}") in grid_mut:
        if has_explicit_seat:
            return veh_id, _shift_key_for_seat(base_shf, explicit_seat)
        if not is_open_shift_entity(ent_name) and not _is_pto_or_time_off_entity(
            ent_name
        ):
            norm_d = normalize_driver_name(ent_name)
            occ2 = str(
                grid_mut.get((day_idx, veh_id, f"{base_shf}{SEAT_2_SUFFIX}"), "")
            ).strip()
            if _occupant_matches_driver(occ2, norm_d):
                return veh_id, f"{base_shf}{SEAT_2_SUFFIX}"
            return veh_id, base_shf
        occ1 = str(grid_mut.get((day_idx, veh_id, base_shf), OPEN_SHIFT_LABEL)).strip()
        occ2 = str(
            grid_mut.get(
                (day_idx, veh_id, f"{base_shf}{SEAT_2_SUFFIX}"), OPEN_SHIFT_LABEL
            )
        ).strip()
        if not _is_open_or_unassigned_cell(occ1) and _is_open_or_unassigned_cell(occ2):
            return veh_id, f"{base_shf}{SEAT_2_SUFFIX}"
        return veh_id, base_shf

    return veh_id, base_shf


def _assert_no_same_day_double_booking_grid(
    grid_mut: dict[tuple[int, str, str], str],
    day_idx: int,
    driver_name: str,
    *,
    ignore_slots: set[tuple[int, str, str]] | None = None,
) -> None:
    """Raises `SwapConflictError` if `driver_name` already holds another slot on `day_idx` in `grid_mut`."""
    if is_open_shift_entity(driver_name) or _is_pto_or_time_off_entity(driver_name):
        return
    norm_d = normalize_driver_name(driver_name)
    ignored = ignore_slots or set()
    for (t_k, v_k, s_k), occ_k in grid_mut.items():
        if (
            t_k == day_idx
            and (t_k, v_k, s_k) not in ignored
            and _occupant_matches_driver(occ_k, norm_d)
        ):
            raise SwapConflictError(
                f"Driver '{norm_d}' is already scheduled on day {day_idx} "
                f"(Van {v_k} {s_k}); same-day double-booking is not allowed."
            )


def _assert_slot_occupant_grid(
    grid_mut: dict[tuple[int, str, str], str],
    slot: tuple[int, str, str],
    expected_entity: str,
    *,
    allow_called_out: bool = True,
) -> None:
    """Verifies `grid_mut[slot]` matches `expected_entity` before applying a mutation."""
    cur_occ = str(grid_mut.get(slot, OPEN_SHIFT_LABEL)).strip()
    if is_open_shift_entity(expected_entity):
        if not allow_called_out and _is_called_out_cell(cur_occ):
            raise SwapConflictError(
                f"Slot day {slot[0]} Van {slot[1]} ({slot[2]}) is marked '{cur_occ}' "
                "and must be vacated to OPEN before pickup."
            )
        if cur_occ and not (
            is_open_shift_entity(cur_occ)
            or _is_open_or_unassigned_cell(cur_occ)
            or (allow_called_out and _is_called_out_cell(cur_occ))
        ):
            raise SwapConflictError(
                f"Slot day {slot[0]} Van {slot[1]} ({slot[2]}) is already occupied by '{cur_occ}' and is not open."
            )
        return
    norm_expected = normalize_driver_name(expected_entity)
    if not _occupant_matches_driver(cur_occ, norm_expected):
        raise SwapConflictError(
            f"Slot day {slot[0]} Van {slot[1]} ({slot[2]}) is occupied by '{cur_occ or 'OPEN'}', "
            f"expected '{norm_expected}'."
        )


def _apply_swap_or_revert_on_schedule_result(
    res: ScheduleResult,
    swap_req: SwapRequest,
    revert: bool = False,
) -> ScheduleResult:
    """
    Applies or reverts a `SwapRequest` directly on an in-memory `ScheduleResult` (stacked block),
    verifying occupant identity and rejecting same-day double-bookings.
    """
    mut_res = deepcopy(res)
    grid_mut = dict(mut_res.grid_lookup)
    horizon = int(mut_res.cycle_dates.cycle_length_days)

    d1_veh = (swap_req.driver1Vehicle or "").strip()
    d2_veh = (swap_req.driver2Vehicle or "").strip()

    if _is_pto_or_time_off_entity(swap_req) or _is_pto_or_time_off_entity(
        swap_req.driver1
    ):
        pto_days, vacated_map = _extract_pto_days_and_slots(swap_req)
        if not pto_days:
            fallback_d1 = (
                int(swap_req.driver1DayIdx)
                if swap_req.driver1DayIdx is not None
                else _resolve_single_day_idx_from_text(
                    swap_req.driver1Day, block_res=mut_res
                )
            )
            fallback_d2 = (
                int(swap_req.driver2DayIdx)
                if swap_req.driver2DayIdx is not None
                else _resolve_single_day_idx_from_text(
                    swap_req.driver2Day, block_res=mut_res
                )
            )
            pto_days = sorted(
                {
                    int(idx)
                    for idx in (fallback_d1, fallback_d2)
                    if idx is not None and 0 <= int(idx) < horizon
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
                    d_prof.unavailable_days = sorted(
                        set(d_prof.unavailable_days) | {d_idx}
                    )
                for (t_k, v_k, s_k), occ_k in list(grid_mut.items()):
                    if t_k == d_idx and _occupant_matches_driver(occ_k, norm_d1):
                        grid_mut[(t_k, v_k, s_k)] = OPEN_SHIFT_LABEL
        else:
            # Validate all vacated slots before reverting (occupant + same-day double-booking guards)
            for d_idx in pto_days:
                if d_idx in vacated_map:
                    shf_v, veh_v = vacated_map[d_idx]
                    norm_shf_v = _normalize_shift_preserving_seat(shf_v)
                    _assert_slot_occupant_grid(
                        grid_mut, (d_idx, veh_v, norm_shf_v), OPEN_SHIFTS_KEY
                    )
                    _assert_no_same_day_double_booking_grid(grid_mut, d_idx, norm_d1)
            for d_idx in pto_days:
                if d_prof is not None:
                    d_prof.unavailable_days = [
                        x for x in d_prof.unavailable_days if x != d_idx
                    ]
                if d_idx in vacated_map:
                    shf_v, veh_v = vacated_map[d_idx]
                    norm_shf_v = _normalize_shift_preserving_seat(shf_v)
                    grid_mut[(d_idx, veh_v, norm_shf_v)] = norm_d1
        assignments, clean_grid, driver_lookup = (
            _rebuild_assignments_and_lookups_from_grid(
                grid_mut,
                mut_res.fleet,
                mut_res.driver_profiles,
                mut_res.cycle_dates,
                existing_driver_lookup=mut_res.driver_lookup,
            )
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

    is_pickup_mode = swap_req.request_kind == "pickup" or (
        swap_req.request_kind is None
        and (
            swap_req.openShiftRequestMode == "pickup"
            or (
                resolved_d1_idx is None
                and is_open_shift_entity(swap_req.driver2)
                and resolved_d2_idx is not None
            )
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
        slot1 = (day1, res_v1, res_s1_key)
        if not revert:
            _assert_slot_occupant_grid(grid_mut, slot1, norm_d1)
            _assert_no_same_day_double_booking_grid(
                grid_mut, day1, norm_d2, ignore_slots={slot1}
            )
            grid_mut[slot1] = norm_d2
        else:
            _assert_slot_occupant_grid(grid_mut, slot1, norm_d2)
            _assert_no_same_day_double_booking_grid(
                grid_mut, day1, norm_d1, ignore_slots={slot1}
            )
            grid_mut[slot1] = norm_d1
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
        slot2 = (t_day, res_v2, res_s2_key)
        if not revert:
            _assert_slot_occupant_grid(
                grid_mut, slot2, OPEN_SHIFTS_KEY, allow_called_out=False
            )
            _assert_no_same_day_double_booking_grid(grid_mut, t_day, swap_req.driver1)
            grid_mut[slot2] = normalize_driver_name(swap_req.driver1)
        else:
            _assert_slot_occupant_grid(grid_mut, slot2, swap_req.driver1)
            grid_mut[slot2] = OPEN_SHIFT_LABEL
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
        slot1 = (day1, res_v1, res_s1_key)
        slot2 = (day2, res_v2, res_s2_key)
        if not revert:
            _assert_slot_occupant_grid(grid_mut, slot1, swap_req.driver1)
            if not _is_pto_or_time_off_entity(swap_req.driver2):
                _assert_slot_occupant_grid(grid_mut, slot2, swap_req.driver2)
            _assert_no_same_day_double_booking_grid(
                grid_mut, day2, swap_req.driver1, ignore_slots={slot1, slot2}
            )
            _assert_no_same_day_double_booking_grid(
                grid_mut, day1, swap_req.driver2, ignore_slots={slot1, slot2}
            )
            occ1 = (
                OPEN_SHIFT_LABEL
                if (
                    is_open_shift_entity(swap_req.driver2)
                    or _is_pto_or_time_off_entity(swap_req.driver2)
                )
                else normalize_driver_name(swap_req.driver2)
            )
            occ2 = (
                OPEN_SHIFT_LABEL
                if is_open_shift_entity(swap_req.driver1)
                else normalize_driver_name(swap_req.driver1)
            )
        else:
            expected_cur_slot1 = (
                OPEN_SHIFTS_KEY
                if is_open_shift_entity(swap_req.driver2)
                else swap_req.driver2
            )
            expected_cur_slot2 = (
                OPEN_SHIFTS_KEY
                if is_open_shift_entity(swap_req.driver1)
                else swap_req.driver1
            )
            _assert_slot_occupant_grid(grid_mut, slot1, expected_cur_slot1)
            if not _is_pto_or_time_off_entity(swap_req.driver2):
                _assert_slot_occupant_grid(grid_mut, slot2, expected_cur_slot2)
            _assert_no_same_day_double_booking_grid(
                grid_mut, day1, swap_req.driver1, ignore_slots={slot1, slot2}
            )
            if not _is_pto_or_time_off_entity(swap_req.driver2):
                _assert_no_same_day_double_booking_grid(
                    grid_mut, day2, swap_req.driver2, ignore_slots={slot1, slot2}
                )
            occ1 = (
                OPEN_SHIFT_LABEL
                if is_open_shift_entity(swap_req.driver1)
                else normalize_driver_name(swap_req.driver1)
            )
            occ2 = (
                OPEN_SHIFT_LABEL
                if (
                    is_open_shift_entity(swap_req.driver2)
                    or _is_pto_or_time_off_entity(swap_req.driver2)
                )
                else normalize_driver_name(swap_req.driver2)
            )
        grid_mut[slot1] = occ1
        if not _is_pto_or_time_off_entity(swap_req.driver2):
            grid_mut[slot2] = occ2

    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
        grid_mut,
        mut_res.fleet,
        mut_res.driver_profiles,
        mut_res.cycle_dates,
        existing_driver_lookup=mut_res.driver_lookup,
    )
    mut_res.assignments = assignments
    mut_res.grid_lookup = clean_grid
    mut_res.driver_lookup = driver_lookup
    return mut_res


async def _execute_swap_status_update(
    request_id: str,
    payload: SwapStatusUpdatePayload,
    *,
    auth_context: AuthContext | None = None,
    allow_revert: bool = False,
    driver_email_map: Mapping[str, str] | None = None,
    persisted_smtp_config: Mapping[str, Any] | None = None,
    ephemeral_smtp_password: str | None = None,
    today: date | None = None,
) -> SwapMutationResult:
    """
    Updates a swap request's approval status across primary or stacked schedule blocks
    under canonical `SELECT ... FOR UPDATE` locks (`SwapRequest` -> `Meta(1)` -> `Meta(3)`),
    freshly revalidating block existence, non-past shift dates (`>= today`), occupancy, and
    cross-block conflicts. Allows `Pending -> Declined` on archived blocks (`scheduleUpdated=False`).
    Offloads SMTP post-commit outside any open DB session via `asyncio.to_thread` using
    DB/caller email & SMTP snapshots (zero `_bg_loop` session reads).
    """
    ctx = require_manager(auth_context)
    await init_db()

    new_status = payload.status
    req_snapshot: SwapRequestResponse | None = None
    sched_updated = False
    should_send_email = False
    eff_email_map: dict[str, str] = {}
    eff_smtp_cfg: dict[str, Any] = {}

    async with get_db_session() as session:
        mut_res = await update_swap_status_db(
            request_id,
            payload,
            session,
            auth_context=ctx,
            allow_revert=allow_revert,
            dispatch_email=False,
            today=today,
        )

        # Snapshot DB id=5 email & SMTP settings AFTER Meta(1) -> Meta(3) locks (strict 1 -> 3 -> 5)
        if driver_email_map is None or persisted_smtp_config is None:
            db_emails, db_smtp, _ = await _load_email_and_crew_snapshot_from_db(session)
            eff_email_map = (
                dict(driver_email_map) if driver_email_map is not None else db_emails
            )
            eff_smtp_cfg = (
                dict(persisted_smtp_config)
                if persisted_smtp_config is not None
                else db_smtp
            )
        else:
            eff_email_map = dict(driver_email_map)
            eff_smtp_cfg = dict(persisted_smtp_config)

        await session.commit()
        req_snapshot = mut_res.request
        sched_updated = mut_res.scheduleUpdated
        should_send_email = new_status in ("Approved", "Declined")

    # DB session is now CLOSED; dispatch SMTP post-commit off `_bg_loop` with snapshot
    assert req_snapshot is not None
    email_info: dict[str, Any] = {"sent": False, "recipients": [], "error": None}
    if should_send_email:
        email_info = await _dispatch_status_email_off_loop(
            req_snapshot,
            new_status,
            driver_email_map=eff_email_map,
            persisted_smtp_config=eff_smtp_cfg,
            ephemeral_smtp_password=ephemeral_smtp_password,
        )

    raw_recipients = email_info.get("recipients")
    recipients_list = (
        [str(r) for r in raw_recipients]
        if isinstance(raw_recipients, (list, tuple))
        else []
    )
    raw_error = email_info.get("error")
    error_str = str(raw_error) if raw_error is not None else None

    return SwapMutationResult(
        success=True,
        id=req_snapshot.id,
        status=req_snapshot.status,
        scheduleUpdated=sched_updated,
        emailSent=bool(email_info.get("sent", False)),
        recipients=recipients_list,
        emailError=error_str,
        request=req_snapshot,
    )


async def _execute_time_off_submit(
    driver_name: str,
    week_of_iso: str,
    selected_day_indices: list[int],
    block_res: ScheduleResult,
    reason_notes: str,
    *,
    auth_context: AuthContext | None = None,
    current_passcode_version: int | None = None,
    current_pin_version: int | None = None,
    today: date | None = None,
) -> SwapRequestResponse:
    """
    Creates and persists a Time-Off / PTO / Drop-Shift request in `swap_requests` using
    structured `request_kind`, `pto_day_indices`, `vacated_slots`, and `submitted_by_role`
    columns via `submit_swap_request_db` (fail-closed live block check, `Meta(1) -> Meta(3)`
    locking, non-past date verification, ownership check, and duplicate `Pending` guard).
    """
    norm_drv = normalize_driver_name(driver_name)
    ctx = require_driver_pin(
        norm_drv,
        auth_context,
        current_passcode_version=current_passcode_version,
        current_pin_version=current_pin_version,
        allow_manager=True,
    )

    horizon = (
        int(block_res.cycle_dates.cycle_length_days)
        if (block_res is not None and block_res.cycle_dates is not None)
        else 14
    )
    sorted_days = sorted({int(d) for d in selected_day_indices})
    if not sorted_days or any(not (0 <= d < horizon) for d in sorted_days):
        raise ValueError(
            "At least one valid day index within the cycle is required for Time-Off."
        )

    resolved_week_of = (
        block_res.cycle_dates.week1_start.isoformat()
        if (block_res is not None and block_res.cycle_dates is not None)
        else week_of_iso
    )
    day_map = {d[0]: d for d in block_res.cycle_dates.day_labels}

    day_labels_list: list[str] = []
    shifts_summary_list: list[str] = []
    vacated_slots: list[dict[str, Any]] = []
    first_day_veh = ""

    for d_idx in sorted_days:
        _, wk_n, d_lbl, _ = day_map.get(
            d_idx, (d_idx, (d_idx // 7) + 1, f"Day {d_idx}", "")
        )
        day_labels_list.append(f"{d_lbl} (W{wk_n})")
        exact_seat_info = _get_driver_exact_seat_key_on_day(block_res, norm_drv, d_idx)
        if exact_seat_info is not None:
            exact_shf_key, veh_id, seat_num = exact_seat_info
            c_size = _get_vehicle_crew_size(veh_id, result=block_res)
            seat_tag = f" (Seat {seat_num})" if c_size == 2 else ""
            shifts_summary_list.append(
                f"{d_lbl}: Drop {normalize_raw_shift(exact_shf_key)}{seat_tag} Van {veh_id}"
            )
            vacated_slots.append(
                {
                    "day_idx": int(d_idx),
                    "shift": str(exact_shf_key),
                    "vehicle": str(veh_id),
                }
            )
            if d_idx == sorted_days[0]:
                first_day_veh = str(veh_id)
        else:
            shifts_summary_list.append(f"{d_lbl}: Unscheduled PTO")

    d1_day_str = ", ".join(day_labels_list)[:64]
    d1_shift_str = (
        f"Drop {len(vacated_slots)} Shift(s) + PTO"
        if vacated_slots
        else f"Time Off ({len(sorted_days)} Day{'s' if len(sorted_days) != 1 else ''})"
    )[:64]
    d2_day_str = (
        f"Vacate {len(vacated_slots)} Van(s) to OPEN & Lock PTO"
        if vacated_slots
        else "Lock Requested Day(s) Off as PTO"
    )[:64]

    detail_str = "; ".join(shifts_summary_list)
    clean_reason = reason_notes.strip()
    full_notes = f"Time Off Request ({detail_str})"
    if clean_reason:
        full_notes += f" • Reason: {clean_reason}"

    pto_payload = SwapRequestCreatePayload(
        submittedAt=_pacific_today_iso(),
        weekOf=resolved_week_of,
        driver1=norm_drv,
        driver2=TIME_OFF_PARTNER_KEY,
        driver1DayIdx=sorted_days[0],
        driver1Day=d1_day_str,
        driver1Shift=d1_shift_str,
        driver1Vehicle=first_day_veh,
        driver2DayIdx=sorted_days[-1],
        driver2Day=d2_day_str,
        driver2Shift="PTO / Unavailability",
        driver2Vehicle="",
        openShiftRequestMode="swap",
        requestKind="time_off",
        ptoDayIndices=sorted_days,
        vacatedSlots=vacated_slots,
        notes=full_notes,
        status="Pending",
    )

    await init_db()
    async with get_db_session() as session:
        res = await submit_swap_request_db(
            pto_payload,
            session,
            auth_context=ctx,
            current_passcode_version=current_passcode_version,
            current_pin_version=current_pin_version,
            today=today,
        )
        await session.commit()
        return res.request


async def _execute_list_swaps(
    status_filter: str | None = None,
    week_of: str | None = None,
    *,
    auth_context: AuthContext | None = None,
    current_passcode_version: int | None = None,
    current_pin_version: int | None = None,
) -> list[SwapRequestResponse]:
    """Loads submitted shift swap and open shift requests inside a managed `AsyncSession`."""
    async with get_db_session() as session:
        return await list_swap_requests_db(
            session,
            status_filter=status_filter,
            week_of=week_of,
            auth_context=auth_context,
            current_passcode_version=current_passcode_version,
            current_pin_version=current_pin_version,
        )


async def _execute_mark_slot_open(
    day_idx: int,
    vehicle_id: str,
    shift: str,
    block_week_of: str | None = None,
    *,
    auth_context: AuthContext | None = None,
) -> None:
    """
    Manager utility: Vacates a specific slot and marks it as OPEN (Unfilled).
    Raises `LookupError` if a non-primary `block_week_of` is not found in stacked blocks.
    """
    require_manager(auth_context)
    await init_db()
    async with get_db_session() as session:
        primary_cd_orm = await session.get(CycleDateConfigORM, 1)
        primary_week_of = (
            primary_cd_orm.week1_start.isoformat()
            if primary_cd_orm is not None
            else "2026-10-25"
        )

        if block_week_of and block_week_of != primary_week_of:
            stacked_wrapper = await _load_json_meta_row(
                session, STACKED_BLOCKS_META_ID, for_update=True
            )
            blocks_raw: list[dict[str, Any]] = (
                list(stacked_wrapper.get("blocks", []))
                if isinstance(stacked_wrapper, dict)
                else []
            )
            roster_drivers = await _load_roster_drivers_from_db(session)
            for idx, b in enumerate(blocks_raw):
                b_wk = str(
                    b.get("block_id")
                    or (b.get("cycle_dates") or {}).get("week1_start", "")
                )
                if b_wk == block_week_of:
                    b_res = _deserialize_schedule_result(b)
                    _merge_roster_drivers_into_result(b_res, roster_drivers)
                    b_res.grid_lookup[(day_idx, vehicle_id, shift)] = OPEN_SHIFT_LABEL
                    assignments, clean_grid, driver_lookup = (
                        _rebuild_assignments_and_lookups_from_grid(
                            b_res.grid_lookup,
                            b_res.fleet,
                            b_res.driver_profiles,
                            b_res.cycle_dates,
                            existing_driver_lookup=b_res.driver_lookup,
                        )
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
            raise LookupError(
                f"Schedule block '{block_week_of}' not found in stacked blocks."
            )

        existing_stmt = (
            select(AssignmentRecordORM)
            .where(
                and_(
                    AssignmentRecordORM.day_idx == day_idx,
                    AssignmentRecordORM.vehicle == vehicle_id,
                    AssignmentRecordORM.shift == shift,
                )
            )
            .with_for_update()
        )
        existing_orm = (await session.execute(existing_stmt)).scalars().first()
        vacated_driver = existing_orm.driver if existing_orm is not None else None
        if existing_orm is not None:
            await session.delete(existing_orm)

        meta_orm = (
            (
                await session.execute(
                    select(ActiveScheduleMetadataORM)
                    .where(ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )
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


EXCUSED_CALLOUT_CATEGORIES: frozenset[str] = frozenset(
    {"excused_sick", "excused_pto", "excused_other"}
)
UNEXCUSED_CALLOUT_CATEGORY: str = "unexcused_callout"
VALID_CALLOUT_CATEGORIES: frozenset[str] = EXCUSED_CALLOUT_CATEGORIES | {
    UNEXCUSED_CALLOUT_CATEGORY
}


def _require_explicit_manager_callout(
    auth_context: AuthContext | None,
) -> AuthContext:
    """Fail-closed Dispatch Manager guard for call-out mutations (`D-003`)."""
    if auth_context is None:
        raise AuthorizationError(
            "Explicit Dispatch Manager auth_context is required for call-out mutations."
        )
    return require_manager(auth_context)


def _validate_callout_excused_category(
    is_excused: bool,
    incident_category: str | None = None,
) -> tuple[bool, str]:
    """Validates `is_excused` <-> `incident_category` parity matching `call_out_records` CHECK."""
    if not isinstance(is_excused, bool):
        raise TypeError(f"is_excused must be a bool, got {is_excused!r}.")
    cleaned = str(incident_category or "").strip().lower()
    if not cleaned:
        return (
            is_excused,
            "excused_other" if is_excused else UNEXCUSED_CALLOUT_CATEGORY,
        )
    if not is_excused:
        if cleaned != UNEXCUSED_CALLOUT_CATEGORY:
            raise ValueError(
                f"Unexcused call-out must use category '{UNEXCUSED_CALLOUT_CATEGORY}', "
                f"got {cleaned!r}."
            )
        return (False, UNEXCUSED_CALLOUT_CATEGORY)
    if cleaned not in EXCUSED_CALLOUT_CATEGORIES:
        raise ValueError(
            f"Excused call-out must use one of {sorted(EXCUSED_CALLOUT_CATEGORIES)}, "
            f"got {cleaned!r}."
        )
    return (True, cleaned)


class AttendanceConflictError(ValueError):
    """Raised when an attendance write conflicts with an existing or concurrently updated record."""


def _validate_callout_cancellation_details(
    scheduled_start_time: datetime | None = None,
    cancelled_at: datetime | None = None,
    notice_minutes: int | None = None,
) -> tuple[datetime | None, datetime | None, int | None]:
    """Validates optional call-out timing fields (`notice_minutes >= 0`, tz-aware instants)."""
    norm_sched = normalize_aware_utc_datetime(
        scheduled_start_time, "scheduled_start_time"
    )
    norm_canc = normalize_aware_utc_datetime(cancelled_at, "cancelled_at")
    if notice_minutes is not None:
        if isinstance(notice_minutes, bool) or not isinstance(notice_minutes, int):
            raise TypeError(
                f"notice_minutes must be an int or None, got {type(notice_minutes).__name__}."
            )
        if notice_minutes < 0:
            raise ValueError(f"notice_minutes must be >= 0, got {notice_minutes}.")
        norm_notice: int | None = int(notice_minutes)
    elif norm_sched is not None and norm_canc is not None:
        delta_seconds = int((norm_sched - norm_canc).total_seconds())
        norm_notice = max(0, delta_seconds // 60)
    else:
        norm_notice = None
    return (norm_sched, norm_canc, norm_notice)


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
    isExcused: bool | None = None
    incidentCategory: str | None = None
    scheduledStartTime: datetime | None = None
    cancelledAt: datetime | None = None
    noticeMinutes: int | None = None
    notes: str
    createdAt: str


def _callout_orm_to_response(
    co_orm: CallOutRecordORM, *, redacted: bool = False
) -> CallOutRecordResponse:
    """Converts `CallOutRecordORM` to `CallOutRecordResponse`, redacting manager-only fields when requested."""
    payload = co_orm.to_dict()
    if redacted:
        payload["isExcused"] = None
        payload["incidentCategory"] = None
        payload["scheduledStartTime"] = None
        payload["cancelledAt"] = None
        payload["noticeMinutes"] = None
        payload["notes"] = ""
    else:
        payload["scheduledStartTime"] = coerce_db_utc_datetime(
            co_orm.scheduled_start_time
        )
        payload["cancelledAt"] = coerce_db_utc_datetime(co_orm.cancelled_at)
        payload["noticeMinutes"] = (
            int(co_orm.notice_minutes) if co_orm.notice_minutes is not None else None
        )
    return CallOutRecordResponse(**payload)


async def _execute_mark_slot_called_out(
    day_idx: int,
    vehicle_id: str,
    shift: str,
    driver_name: str,
    block_week_of: str | None = None,
    vacate_to_open: bool = False,
    notes: str = "",
    *,
    is_excused: bool = False,
    incident_category: str | None = None,
    scheduled_start_time: datetime | None = None,
    cancelled_at: datetime | None = None,
    notice_minutes: int | None = None,
    allow_overwrite_existing: bool = False,
    auth_context: AuthContext | None = None,
) -> CallOutRecordResponse:
    """
    Manager utility: Marks a scheduled shift as 'Called Out' for `driver_name` under row locks.
    Raises `LookupError` if a non-primary `block_week_of` is not found in stacked blocks.
    """
    _require_explicit_manager_callout(auth_context)
    validated_excused, validated_category = _validate_callout_excused_category(
        is_excused, incident_category
    )
    norm_sched, norm_canc, norm_notice = _validate_callout_cancellation_details(
        scheduled_start_time=scheduled_start_time,
        cancelled_at=cancelled_at,
        notice_minutes=notice_minutes,
    )
    await init_db()
    norm_drv = normalize_driver_name(driver_name)
    grid_cell_val = (
        OPEN_SHIFT_LABEL if vacate_to_open else _format_called_out_cell(norm_drv)
    )
    now_utc = datetime.now(UTC)

    async with get_db_session() as session:
        primary_cd_orm = await session.get(CycleDateConfigORM, 1)
        primary_week_of = (
            primary_cd_orm.week1_start.isoformat()
            if primary_cd_orm is not None
            else "2026-10-25"
        )
        primary_len = (
            int(primary_cd_orm.cycle_length_days) if primary_cd_orm is not None else 14
        )
        is_non_primary = bool(block_week_of and block_week_of != primary_week_of)
        target_week_of = block_week_of or primary_week_of

        stacked_blocks: list[dict[str, Any]] = []
        stacked_match_idx: int | None = None
        target_horizon = primary_len
        if is_non_primary:
            stacked_wrapper = await _load_json_meta_row(
                session, STACKED_BLOCKS_META_ID, for_update=True
            )
            stacked_blocks = (
                list(stacked_wrapper.get("blocks", []))
                if isinstance(stacked_wrapper, dict)
                else []
            )
            for idx, b in enumerate(stacked_blocks):
                b_wk = str(
                    b.get("block_id")
                    or (b.get("cycle_dates") or {}).get("week1_start", "")
                )
                if b_wk == block_week_of:
                    stacked_match_idx = idx
                    target_horizon = int(
                        (b.get("cycle_dates") or {}).get("cycle_length_days", 14)
                    )
                    break
            if stacked_match_idx is None:
                raise LookupError(
                    f"Schedule block '{block_week_of}' not found in stacked blocks."
                )

        try:
            blk_start_dt = date.fromisoformat(target_week_of[:10])
        except (ValueError, TypeError):
            blk_start_dt = date(2026, 10, 25)
        day_tuples = generate_day_labels(blk_start_dt, target_horizon)
        day_map = {d[0]: d for d in day_tuples}
        _, _, short_lbl, iso_dt = day_map.get(
            day_idx, (day_idx, (day_idx // 7) + 1, f"Day {day_idx}", target_week_of)
        )

        existing_co_stmt = (
            select(CallOutRecordORM)
            .where(
                and_(
                    CallOutRecordORM.calendar_date == iso_dt,
                    func.lower(CallOutRecordORM.driver) == norm_drv.lower(),
                    CallOutRecordORM.vehicle == vehicle_id,
                    CallOutRecordORM.shift == shift,
                )
            )
            .with_for_update()
        )
        co_orm = (await session.execute(existing_co_stmt)).scalars().first()
        if co_orm is not None:
            if not allow_overwrite_existing:
                existing_label = (
                    f"Excused ({co_orm.incident_category})"
                    if co_orm.is_excused
                    else "Unexcused"
                )
                raise AttendanceConflictError(
                    f"A call-out ({existing_label}) is already logged for {norm_drv} on "
                    f"{iso_dt} (Van {vehicle_id} {shift}). Refresh and use 1-Click "
                    "Reclassification to change its classification."
                )
            co_orm.vacated_to_open = bool(vacate_to_open)
            co_orm.is_excused = validated_excused
            co_orm.incident_category = validated_category
            if norm_sched is not None:
                co_orm.scheduled_start_time = norm_sched
            if norm_canc is not None:
                co_orm.cancelled_at = norm_canc
            if norm_notice is not None:
                co_orm.notice_minutes = norm_notice
            co_orm.notes = notes.strip() or co_orm.notes
            co_orm.created_at = now_utc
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
                is_excused=validated_excused,
                incident_category=validated_category,
                scheduled_start_time=norm_sched,
                cancelled_at=norm_canc,
                notice_minutes=norm_notice,
                notes=notes.strip(),
                created_at=now_utc,
            )
            session.add(co_orm)
        await session.flush()

        if is_non_primary and stacked_match_idx is not None:
            b = stacked_blocks[stacked_match_idx]
            roster_drivers = await _load_roster_drivers_from_db(session)
            b_res = _deserialize_schedule_result(b)
            _merge_roster_drivers_into_result(b_res, roster_drivers)
            b_res.grid_lookup[(day_idx, vehicle_id, shift)] = grid_cell_val
            assignments, clean_grid, driver_lookup = (
                _rebuild_assignments_and_lookups_from_grid(
                    b_res.grid_lookup,
                    b_res.fleet,
                    b_res.driver_profiles,
                    b_res.cycle_dates,
                    existing_driver_lookup=b_res.driver_lookup,
                )
            )
            b_res.assignments = assignments
            b_res.grid_lookup = clean_grid
            b_res.driver_lookup = driver_lookup
            stacked_blocks[stacked_match_idx] = _serialize_schedule_result(
                b_res,
                block_label=str(b.get("block_label", "")),
                notes=str(b.get("notes", "")),
            )
            await _save_json_meta_row(
                session,
                STACKED_BLOCKS_META_ID,
                status_label=f"STACKED_BLOCKS ({len(stacked_blocks)})",
                payload={"blocks": stacked_blocks},
            )
            await session.commit()
            await session.refresh(co_orm)
            return _callout_orm_to_response(co_orm, redacted=False)

        existing_stmt = (
            select(AssignmentRecordORM)
            .where(
                and_(
                    AssignmentRecordORM.day_idx == day_idx,
                    AssignmentRecordORM.vehicle == vehicle_id,
                    AssignmentRecordORM.shift == shift,
                )
            )
            .with_for_update()
        )
        existing_orm = (await session.execute(existing_stmt)).scalars().first()
        if existing_orm is not None:
            await session.delete(existing_orm)

        meta_orm = (
            (
                await session.execute(
                    select(ActiveScheduleMetadataORM)
                    .where(ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID)
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )
        if meta_orm is not None:
            grid_serialized = dict(meta_orm.grid_lookup_serialized or {})
            driver_serialized = dict(meta_orm.driver_lookup_serialized or {})
            grid_serialized[f"{day_idx}|{vehicle_id}|{shift}"] = grid_cell_val
            base_shf = normalize_raw_shift(shift)
            driver_serialized[f"{norm_drv}|{day_idx}"] = (
                ["OFF", "—"]
                if vacate_to_open
                else [f"CALLED OUT ({base_shf})", vehicle_id]
            )
            await _persist_active_schedule_metadata_in_db(
                session, meta_orm, grid_serialized, driver_serialized
            )

        await session.commit()
        await session.refresh(co_orm)
        return _callout_orm_to_response(co_orm, redacted=False)


async def _execute_list_call_out_records(
    week_of: str | None = None,
    *,
    auth_context: AuthContext | None = None,
    current_passcode_version: int | None = None,
    current_pin_version: int | None = None,
) -> list[CallOutRecordResponse]:
    """
    Loads persisted `CallOutRecordORM` rows from PostgreSQL.
    Managers view all records; PIN-verified Drivers view only their own records after
    fail-closed DB version re-validation (`passcode_version` and `pin_version`).
    """
    ctx = require_passcode(
        auth_context, current_passcode_version=current_passcode_version
    )
    await init_db()
    async with get_db_session() as session:
        await _enforce_db_version_rechecks(
            ctx,
            session,
            current_passcode_version=current_passcode_version,
            current_pin_version=current_pin_version,
        )
        stmt = select(CallOutRecordORM).order_by(
            CallOutRecordORM.calendar_date.desc(),
            CallOutRecordORM.created_at.desc(),
            CallOutRecordORM.id.desc(),
        )
        if week_of:
            stmt = stmt.where(CallOutRecordORM.week_of == week_of)
        if not ctx.is_manager:
            if not (ctx.driver_pin_verified and ctx.driver_name):
                return []
            stmt = stmt.where(
                func.lower(CallOutRecordORM.driver) == ctx.driver_name.strip().lower()
            )
        rows = (await session.execute(stmt)).scalars().all()
        if ctx.is_manager:
            return [_callout_orm_to_response(r, redacted=False) for r in rows]
        return [_callout_orm_to_response(r, redacted=True) for r in rows]


async def _execute_update_call_out_excused(
    record_id: int | None = None,
    *,
    is_excused: bool,
    incident_category: str | None = None,
    notes: str | None = None,
    scheduled_start_time: datetime | None = None,
    cancelled_at: datetime | None = None,
    notice_minutes: int | None = None,
    calendar_date: str | None = None,
    driver_name: str | None = None,
    vehicle_id: str | None = None,
    shift: str | None = None,
    day_idx: int | None = None,
    day_label: str | None = None,
    week_of: str | None = None,
    vacated_to_open: bool = False,
    expected_is_excused: bool | None = None,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
) -> CallOutRecordResponse:
    """
    Manager utility: Row-locked 1-click excused reclassification for `call_out_records`.

    - When `record_id` is provided, locks and updates that row (raising `LookupError` if missing).
    - When `record_id is None`, matches by natural key `(calendar_date, lower(driver), vehicle, shift)`
      and upserts/materializes a `CallOutRecordORM` row cleanly for grid-only call-outs.
    """
    _require_explicit_manager_callout(auth_context)
    validated_excused, validated_category = _validate_callout_excused_category(
        is_excused, incident_category
    )
    norm_sched, norm_canc, norm_notice = _validate_callout_cancellation_details(
        scheduled_start_time=scheduled_start_time,
        cancelled_at=cancelled_at,
        notice_minutes=notice_minutes,
    )
    if session is None:
        await init_db()

    async def _run(db: AsyncSession) -> CallOutRecordResponse:
        now_utc = datetime.now(UTC)

        async def _lock_slot_siblings(
            cal_iso: str,
            drv_lower: str,
            base_shift: str,
            *,
            include_id: int | None = None,
        ) -> list[CallOutRecordORM]:
            # `include_id` folds the target row into the SAME single ascending lock even
            # when its stored `driver` is a legacy alias / un-normalized spelling that
            # the normalized `lower(driver)` sibling predicate would not match.
            slot_pred = and_(
                CallOutRecordORM.calendar_date == cal_iso,
                func.lower(CallOutRecordORM.driver) == drv_lower,
            )
            where_pred = (
                slot_pred
                if include_id is None
                else or_(slot_pred, CallOutRecordORM.id == int(include_id))
            )
            sib_rows = (
                (
                    await db.execute(
                        select(CallOutRecordORM)
                        .where(where_pred)
                        .order_by(CallOutRecordORM.id.asc())
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                )
                .scalars()
                .all()
            )
            return [
                r
                for r in sib_rows
                if normalize_raw_shift(r.shift) == base_shift
                or (include_id is not None and int(r.id) == int(include_id))
            ]

        def _slot_winner(rows: list[CallOutRecordORM]) -> CallOutRecordORM | None:
            if not rows:
                return None
            return max(
                rows,
                key=lambda r: (
                    coerce_db_utc_datetime(r.created_at)
                    or datetime.min.replace(tzinfo=UTC),
                    int(r.id),
                ),
            )

        if record_id is not None:
            # Resolve the slot key with a plain UNLOCKED read, then acquire row locks
            # exactly once in strictly ascending `id` order via `_lock_slot_siblings`.
            # Locking `record_id` first would invert lock order against a concurrent
            # update of a lower-id sibling (AB-BA deadlock on PostgreSQL).
            slot_key = (
                await db.execute(
                    select(
                        CallOutRecordORM.calendar_date,
                        CallOutRecordORM.driver,
                        CallOutRecordORM.shift,
                    ).where(CallOutRecordORM.id == int(record_id))
                )
            ).first()
            if slot_key is None:
                raise LookupError(f"Call-out record id={record_id} not found.")
            lookup_key = (
                str(slot_key.calendar_date),
                normalize_driver_name(slot_key.driver).strip().lower(),
                normalize_raw_shift(slot_key.shift),
            )
            siblings = await _lock_slot_siblings(*lookup_key, include_id=int(record_id))
            co_orm = next((r for r in siblings if int(r.id) == int(record_id)), None)
            if co_orm is None:
                # Deleted by a concurrent session between the unlocked lookup and the
                # locked fetch (the `id` predicate always matches a surviving row).
                raise LookupError(f"Call-out record id={record_id} not found.")
            locked_key = (
                str(co_orm.calendar_date),
                normalize_driver_name(co_orm.driver).strip().lower(),
                normalize_raw_shift(co_orm.shift),
            )
            if locked_key != lookup_key:
                # Re-keyed to another slot by a concurrent session after the lookup.
                raise AttendanceConflictError(
                    f"Call-out record id={record_id} was moved by another session. "
                    "Refresh to view the current classification."
                )
            winner = _slot_winner(siblings)
            if expected_is_excused is not None and bool(co_orm.is_excused) != bool(
                expected_is_excused
            ):
                raise AttendanceConflictError(
                    f"Call-out for {co_orm.driver} on {co_orm.calendar_date} was already "
                    "updated by another session. Refresh to view the current classification."
                )
            is_winner = winner is None or int(winner.id) == int(co_orm.id)
            has_metadata_edit = (
                notes is not None
                or norm_sched is not None
                or norm_canc is not None
                or norm_notice is not None
            )
            category_unchanged_or_omitted = (
                not str(incident_category or "").strip()
                or str(co_orm.incident_category or "") == validated_category
            )
            superseded_metadata_only = (
                not is_winner
                and bool(co_orm.is_excused) == validated_excused
                and category_unchanged_or_omitted
                and has_metadata_edit
            )
            if not superseded_metadata_only:
                # Reclassification updates the slot winner and aligns sibling rows
                # so the slot never splits across Scorecard/Ranking readers.
                co_orm.is_excused = validated_excused
                co_orm.incident_category = validated_category
                co_orm.created_at = now_utc
                for sib in siblings:
                    if int(sib.id) != int(co_orm.id):
                        sib.is_excused = validated_excused
                        sib.incident_category = validated_category
                        flag_modified(sib, "created_at")
            else:
                # Same (is_excused, incident_category): keep the row's classification
                # and prevent SQLAlchemy's `onupdate=func.now()` from bumping a
                # superseded row past the current slot winner on a metadata-only edit.
                flag_modified(co_orm, "created_at")
            if norm_sched is not None:
                co_orm.scheduled_start_time = norm_sched
            if norm_canc is not None:
                co_orm.cancelled_at = norm_canc
            if norm_notice is not None:
                co_orm.notice_minutes = norm_notice
            if notes is not None:
                co_orm.notes = notes.strip()
        else:
            iso_clean = str(calendar_date or "").strip()[:10]
            if not iso_clean:
                raise ValueError("calendar_date is required when record_id is None.")
            cal_dt = date.fromisoformat(iso_clean)
            norm_drv = normalize_driver_name(str(driver_name or "")).strip()
            clean_veh = str(vehicle_id or "").strip()
            clean_shift = str(shift or "").strip()
            if not (norm_drv and clean_veh and clean_shift):
                raise ValueError(
                    "driver_name, vehicle_id, and shift are required when record_id is None."
                )

            siblings = await _lock_slot_siblings(
                iso_clean, norm_drv.lower(), normalize_raw_shift(clean_shift)
            )
            winner = _slot_winner(siblings)
            co_orm = next(
                (
                    r
                    for r in siblings
                    if r.vehicle == clean_veh and r.shift == clean_shift
                ),
                None,
            )
            if co_orm is not None:
                if expected_is_excused is not None and bool(co_orm.is_excused) != bool(
                    expected_is_excused
                ):
                    raise AttendanceConflictError(
                        f"Call-out for {co_orm.driver} on {co_orm.calendar_date} was already "
                        "updated by another session. Refresh to view the current classification."
                    )
                is_winner = winner is None or int(winner.id) == int(co_orm.id)
                has_metadata_edit = (
                    notes is not None
                    or norm_sched is not None
                    or norm_canc is not None
                    or norm_notice is not None
                )
                category_unchanged_or_omitted = (
                    not str(incident_category or "").strip()
                    or str(co_orm.incident_category or "") == validated_category
                )
                superseded_metadata_only = (
                    not is_winner
                    and bool(co_orm.is_excused) == validated_excused
                    and category_unchanged_or_omitted
                    and has_metadata_edit
                )
                if not superseded_metadata_only:
                    co_orm.is_excused = validated_excused
                    co_orm.incident_category = validated_category
                    co_orm.created_at = now_utc
                    for sib in siblings:
                        if int(sib.id) != int(co_orm.id):
                            sib.is_excused = validated_excused
                            sib.incident_category = validated_category
                            flag_modified(sib, "created_at")
                else:
                    flag_modified(co_orm, "created_at")
                if norm_sched is not None:
                    co_orm.scheduled_start_time = norm_sched
                if norm_canc is not None:
                    co_orm.cancelled_at = norm_canc
                if norm_notice is not None:
                    co_orm.notice_minutes = norm_notice
                if notes is not None:
                    co_orm.notes = notes.strip()
            else:
                resolved_week_of = str(week_of or "").strip()
                if not resolved_week_of:
                    cd_orm = await db.get(CycleDateConfigORM, 1)
                    resolved_week_of = (
                        cd_orm.week1_start.isoformat()
                        if cd_orm is not None
                        else iso_clean
                    )
                if day_idx is not None:
                    resolved_day_idx = int(day_idx)
                else:
                    try:
                        wk_dt = date.fromisoformat(resolved_week_of[:10])
                        resolved_day_idx = max(0, (cal_dt - wk_dt).days)
                    except ValueError:
                        resolved_day_idx = 0
                resolved_day_label = (
                    str(day_label or "").strip()
                    or f"{cal_dt.strftime('%a')} {_ordinal(cal_dt.day)}"
                )
                co_orm = CallOutRecordORM(
                    week_of=resolved_week_of,
                    day_idx=resolved_day_idx,
                    day_label=resolved_day_label,
                    calendar_date=iso_clean,
                    vehicle=clean_veh,
                    shift=clean_shift,
                    driver=norm_drv,
                    vacated_to_open=bool(vacated_to_open),
                    is_excused=validated_excused,
                    incident_category=validated_category,
                    scheduled_start_time=norm_sched,
                    cancelled_at=norm_canc,
                    notice_minutes=norm_notice,
                    notes=(notes or "").strip(),
                    created_at=now_utc,
                )
                db.add(co_orm)
                for sib in siblings:
                    sib.is_excused = validated_excused
                    sib.incident_category = validated_category
                    flag_modified(sib, "created_at")

        if session is None:
            await db.commit()
            await db.refresh(co_orm)
        else:
            await db.flush()
            await db.refresh(co_orm)
        return _callout_orm_to_response(co_orm, redacted=False)

    if session is not None:
        return await _run(session)
    async with get_db_session() as new_session:
        return await _run(new_session)


async def update_call_out_excused(
    record_id: int | None = None,
    *,
    is_excused: bool,
    incident_category: str | None = None,
    notes: str | None = None,
    scheduled_start_time: datetime | None = None,
    cancelled_at: datetime | None = None,
    notice_minutes: int | None = None,
    calendar_date: str | None = None,
    driver_name: str | None = None,
    vehicle_id: str | None = None,
    shift: str | None = None,
    day_idx: int | None = None,
    day_label: str | None = None,
    week_of: str | None = None,
    vacated_to_open: bool = False,
    expected_is_excused: bool | None = None,
    session: AsyncSession | None = None,
    auth_context: AuthContext | None = None,
) -> CallOutRecordResponse:
    """Public Manager-only wrapper for `_execute_update_call_out_excused`."""
    return await _execute_update_call_out_excused(
        record_id,
        is_excused=is_excused,
        incident_category=incident_category,
        notes=notes,
        scheduled_start_time=scheduled_start_time,
        cancelled_at=cancelled_at,
        notice_minutes=notice_minutes,
        calendar_date=calendar_date,
        driver_name=driver_name,
        vehicle_id=vehicle_id,
        shift=shift,
        day_idx=day_idx,
        day_label=day_label,
        week_of=week_of,
        vacated_to_open=vacated_to_open,
        expected_is_excused=expected_is_excused,
        session=session,
        auth_context=auth_context,
    )


async def _execute_clear_call_out_record(
    calendar_date: str,
    driver_name: str,
    day_idx: int,
    vehicle_id: str,
    shift_key: str,
    block_week_of: str | None = None,
    restore_driver_to_slot: bool = True,
    *,
    auth_context: AuthContext | None = None,
) -> None:
    """
    Manager utility: Deletes a specific call-out record matching `(calendar_date, driver, vehicle, shift)`
    and optionally restores the driver onto the schedule slot.
    Raises `LookupError` if a non-primary `block_week_of` is not found in stacked blocks.
    """
    require_manager(auth_context)
    await init_db()
    norm_drv = normalize_driver_name(driver_name)
    async with get_db_session() as session:
        primary_cd_orm = await session.get(CycleDateConfigORM, 1)
        primary_week_of = (
            primary_cd_orm.week1_start.isoformat()
            if primary_cd_orm is not None
            else "2026-10-25"
        )
        is_non_primary = bool(block_week_of and block_week_of != primary_week_of)

        stacked_blocks: list[dict[str, Any]] = []
        stacked_match_idx: int | None = None
        if restore_driver_to_slot and is_non_primary:
            stacked_wrapper = await _load_json_meta_row(
                session, STACKED_BLOCKS_META_ID, for_update=True
            )
            stacked_blocks = (
                list(stacked_wrapper.get("blocks", []))
                if isinstance(stacked_wrapper, dict)
                else []
            )
            for idx, b in enumerate(stacked_blocks):
                b_wk = str(
                    b.get("block_id")
                    or (b.get("cycle_dates") or {}).get("week1_start", "")
                )
                if b_wk == block_week_of:
                    stacked_match_idx = idx
                    break
            if stacked_match_idx is None:
                raise LookupError(
                    f"Schedule block '{block_week_of}' not found in stacked blocks."
                )

        await session.execute(
            delete(CallOutRecordORM).where(
                and_(
                    CallOutRecordORM.calendar_date == calendar_date[:10],
                    func.lower(CallOutRecordORM.driver) == norm_drv.lower(),
                    CallOutRecordORM.vehicle == vehicle_id,
                    CallOutRecordORM.shift == shift_key,
                )
            )
        )

        if restore_driver_to_slot:
            if is_non_primary and stacked_match_idx is not None:
                b = stacked_blocks[stacked_match_idx]
                roster_drivers = await _load_roster_drivers_from_db(session)
                b_res = _deserialize_schedule_result(b)
                _merge_roster_drivers_into_result(b_res, roster_drivers)
                cur_occ = str(
                    b_res.grid_lookup.get((day_idx, vehicle_id, shift_key), "")
                ).strip()
                if _is_called_out_cell(cur_occ) or _is_open_or_unassigned_cell(cur_occ):
                    b_res.grid_lookup[(day_idx, vehicle_id, shift_key)] = norm_drv
                assignments, clean_grid, driver_lookup = (
                    _rebuild_assignments_and_lookups_from_grid(
                        b_res.grid_lookup,
                        b_res.fleet,
                        b_res.driver_profiles,
                        b_res.cycle_dates,
                        existing_driver_lookup=b_res.driver_lookup,
                    )
                )
                b_res.assignments = assignments
                b_res.grid_lookup = clean_grid
                b_res.driver_lookup = driver_lookup
                stacked_blocks[stacked_match_idx] = _serialize_schedule_result(
                    b_res,
                    block_label=str(b.get("block_label", "")),
                    notes=str(b.get("notes", "")),
                )
                await _save_json_meta_row(
                    session,
                    STACKED_BLOCKS_META_ID,
                    status_label=f"STACKED_BLOCKS ({len(stacked_blocks)})",
                    payload={"blocks": stacked_blocks},
                )
            else:
                day_labels = await _resolve_cycle_day_metadata(session)
                day_labels_map = {d[0]: d for d in day_labels}
                meta_orm = (
                    (
                        await session.execute(
                            select(ActiveScheduleMetadataORM)
                            .where(
                                ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID
                            )
                            .with_for_update()
                        )
                    )
                    .scalars()
                    .first()
                )
                grid_serialized: dict[str, str] = (
                    dict(meta_orm.grid_lookup_serialized)
                    if (meta_orm and meta_orm.grid_lookup_serialized)
                    else {}
                )
                existing_drv_lookup: dict[str, list[str]] = (
                    dict(meta_orm.driver_lookup_serialized)
                    if (meta_orm and meta_orm.driver_lookup_serialized)
                    else {}
                )
                cell_key = f"{day_idx}|{vehicle_id}|{shift_key}"
                cur_val = grid_serialized.get(cell_key, "")
                if (
                    _is_called_out_cell(cur_val)
                    or _is_open_or_unassigned_cell(cur_val)
                    or not cur_val
                ):
                    await _set_slot_occupant_in_db(
                        session=session,
                        day_idx=day_idx,
                        vehicle_id=vehicle_id,
                        raw_shift=shift_key,
                        new_occupant=norm_drv,
                        day_labels_map=day_labels_map,
                        grid_serialized=grid_serialized,
                    )
                    existing_drv_lookup.pop(f"{norm_drv}|{day_idx}", None)
                    driver_serialized = await _rebuild_driver_lookup_serialized(
                        session,
                        horizon=len(day_labels),
                        existing_driver_lookup=existing_drv_lookup,
                    )
                    await _persist_active_schedule_metadata_in_db(
                        session, meta_orm, grid_serialized, driver_serialized
                    )

        await session.commit()
