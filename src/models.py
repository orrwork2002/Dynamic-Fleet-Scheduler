"""Domain models for the Seattle Hub 7-Vehicle, 18-Driver Availability-Prioritized Scheduling Engine."""

from __future__ import annotations
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple
import streamlit as st

ALL_VEHICLES: List[str] = ["730", "731", "766", "745", "753", "758", "763"]
OPEN_SHIFTS_KEY: str = "OPEN SHIFTS"
OPEN_SHIFT_LABEL: str = "OPEN (Unfilled)"

DRIVER_EMAILS: Dict[str, str] = {
    "Alex": "alex@example.com",
    "Taylor": "taylor@example.com",
    "Jordan": "jordan@example.com",
    "Morgan": "morgan@example.com",
    "Chris": "chris@example.com",
    "Sam": "sam@example.com",
    "Jamie": "jamie@example.com",
    "Casey": "casey@example.com",
    "Riley": "riley@example.com",
    "Dana": "dana@example.com",
    "Avry": "avery@example.com",
    "Avery": "avery@example.com",
    "Reese": "reese@example.com",
    "Quinn": "quinn@example.com",
    "Dakota": "dakota@example.com",
    "Harper": "harper@example.com",
    "Logan": "logan@example.com",
    "Peyton": "peyton@example.com",
    "Kendall": "kendall@example.com",
}

DRIVER_NAME_ALIASES: Dict[str, str] = {
    "avry": "Avery",
    "avery": "Avery",
    "jamey": "Jamie",
    "jamie": "Jamie",
    "logon": "Logan",
    "logan": "Logan",
    "chris.": "Chris",
    "chris": "Chris",
    "sam.": "Sam",
    "sam": "Sam",
    "danna": "Dana",
    "morgen": "Morgan",
}

def is_open_shift_entity(name: Optional[str]) -> bool:
    """Returns True if `name` represents `OPEN SHIFTS` or an unassigned/open token."""
    if not name:
        return False
    u = name.strip().upper()
    return (
        u == OPEN_SHIFTS_KEY
        or u in {"OPEN", "OPEN SHIFT", "OPEN SLOT", "OPEN SLOTS", "OPEN (UNFILLED)", "UNASSIGNED"}
        or u.startswith("OPEN ")
    )

def normalize_driver_name(raw_name: Optional[str]) -> str:
    """Normalizes driver name aliases (e.g. 'Avry' -> 'Avery') while preserving 'OPEN SHIFTS'."""
    if not raw_name:
        return ""
    cleaned = raw_name.strip()
    if is_open_shift_entity(cleaned):
        return OPEN_SHIFTS_KEY
    return DRIVER_NAME_ALIASES.get(cleaned.lower(), cleaned)

def normalize_raw_shift(shift_str: Optional[str]) -> str:
    """Maps UI shift labels like 'Morning Shift' or 'Afternoon Shift' to 'Morning' or 'Afternoon'."""
    if shift_str and "morning" in shift_str.lower():
        return "Morning"
    return "Afternoon"


WEEKDAY_NAMES: List[str] = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]


def _ordinal(n: int) -> str:
    if 11 <= (n % 100) <= 13:
        return f"{n}th"
    return f"{n}" + {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def generate_day_labels(start_date: date, cycle_length_days: int = 14) -> List[Tuple[int, int, str, str]]:
    """Dynamically generates (day_idx, week_num, short_label, iso_date) from any start_date."""
    labels: List[Tuple[int, int, str, str]] = []
    for i in range(cycle_length_days):
        cur = start_date + timedelta(days=i)
        wk = (i // 7) + 1
        short_lbl = f"{cur.strftime('%a')} {_ordinal(cur.day)}"
        labels.append((i, wk, short_lbl, cur.isoformat()))
    return labels


@dataclass
class VehicleSpec:
    """Section 1: Active Fleet & Shift Capacity Engine vehicle specification."""
    vehicle_id: str
    status: str  # "Active" or "Grounded"
    shifts_per_day: int = 2
    grounded_from_day_idx: Optional[int] = None
    crew_size: int = 1

    @property
    def is_active(self) -> bool:
        return self.status.strip().lower() == "active"

    def is_active_on_day(self, day_idx: int) -> bool:
        """Returns True if the vehicle is active on a specific day_idx (0..13)."""
        if self.is_active:
            return True
        if self.grounded_from_day_idx is not None and day_idx < self.grounded_from_day_idx:
            return True
        return False

    @property
    def crew_size(self) -> int:  # type: ignore[no-redef]
        return _get_vehicle_crew_size(self)

    @crew_size.setter
    def crew_size(self, value: int) -> None:
        if isinstance(value, property) or value is None:
            return
        _set_vehicle_crew_size_attr(self, value)

    @property
    def shifts_per_week(self) -> int:
        return sum(self.shifts_per_day for d in range(7) if self.is_active_on_day(d))

    @property
    def two_week_shift_demand(self) -> int:
        base_dem = sum(self.shifts_per_day for d in range(14) if self.is_active_on_day(d))
        return base_dem * _get_vehicle_crew_size(self)


@dataclass
class SystemConstraintParams:
    """Section 2: System Constraint Parameters from the Control Panel."""
    max_shifts_per_driver_day: int = 1
    high_availability_threshold_days: int = 6
    target_band_min: int = 7
    target_band_max: int = 9
    fair_share_target_avg: int = 8
    total_driver_headcount: int = 18
    morning_drivers_headcount: int = 9
    afternoon_drivers_headcount: int = 9


@dataclass
class CycleDateConfig:
    """Section 3: Modular Cycle Date Engine configuration."""
    week1_start: date = date(2026, 10, 25)
    cycle_length_days: int = 14

    @property
    def week1_end(self) -> date:
        return self.week1_start + timedelta(days=6)

    @property
    def week2_start(self) -> date:
        return self.week1_start + timedelta(days=7)

    @property
    def week2_end(self) -> date:
        return self.week1_start + timedelta(days=self.cycle_length_days - 1)

    @property
    def day_labels(self) -> List[Tuple[int, int, str, str]]:
        return generate_day_labels(self.week1_start, self.cycle_length_days)

    @property
    def window_summary(self) -> str:
        return f"{self.week1_start.strftime('%b %d, %Y')} – {self.week2_end.strftime('%b %d, %Y')}"


@dataclass
class DriverProfile:
    """Section 4: Driver Roster, Day-by-Day Availability, Custom Rules & Priority Shift Allocator."""
    name: str
    shift_type: str          # "Morning" or "Afternoon"
    status: str              # "Active" or "Inactive"
    avail_days_per_wk: int   # Automatically synced with len(available_weekdays)
    min_wkly: int            # Minimum shifts/week (e.g. 3)
    max_wkly: int            # Maximum shifts/week (e.g. 3, 4, or 5)
    target_2wk: int          # 2-Week Target shifts (e.g. 6, 7, 8, or 9)
    target_w1: int           # Week 1 Target shifts
    target_w2: int           # Week 2 Target shifts
    preferred_vehicles: List[str] = field(default_factory=list)
    available_weekdays: List[int] = field(default_factory=lambda: [0, 1, 2, 3, 4, 5, 6])
    unavailable_days: List[int] = field(default_factory=list)
    require_consecutive_days: bool = False
    min_weekend_days_off: int = 0
    max_consecutive_days: int = 5
    priority_boost: bool = False
    previous_cycle_shifts: int = 8
    last_30_days_shifts: int = 16
    custom_notes: str = ""
    two_person_qualified: bool = False

    @property
    def available_weekdays_label(self) -> str:
        return ", ".join(WEEKDAY_NAMES[i] for i in sorted(self.available_weekdays) if 0 <= i <= 6)

    @property
    def two_person_qualified(self) -> bool:  # type: ignore[no-redef]
        return _is_driver_two_person_qualified(self)

    @two_person_qualified.setter
    def two_person_qualified(self, value: bool) -> None:
        if isinstance(value, property) or value is None:
            return
        _set_driver_qualified_attr(self, value)


@dataclass
class SolverConfig:
    """Execution and penalty weight settings for Google OR-Tools CP-SAT."""
    time_limit_seconds: float = 15.0
    num_search_workers: int = 8
    enforce_exact_weekly_targets: bool = False
    strict_shift_type: bool = True
    freeze_before_day_idx: int = 0
    preserve_existing_schedule: bool = True
    weight_2wk_variance: int = 1200
    weight_weekly_split_variance: int = 250
    weight_priority_boost_bonus: int = 600
    weight_30d_equity_bonus: int = 350
    weight_preferred_vehicle: int = 12000
    weight_vehicle_consistency: int = 400
    weight_consecutive_days: int = 40
    weight_reference_similarity: int = 10
    weight_day_work_change: int = 450
    weight_unaffected_vehicle_change: int = 1400


@dataclass
class AssignmentRecord:
    """Single shift assignment record."""
    day_idx: int
    week_num: int
    day_label: str
    calendar_date: str
    vehicle: str
    shift: str
    driver: str


@dataclass
class HistoricalCycleRecord:
    """Saved record of a past 2-week schedule cycle stored in history/schedule_archive.json."""
    record_id: str
    cycle_label: str
    saved_at: str
    driver_shift_counts: Dict[str, int]
    driver_targets: Dict[str, int]
    grid_lookup_serialized: Dict[str, str]
    notes: str = ""


@dataclass
class ScheduleResult:
    """Container for solver output, Control Panel metrics, and structured views for UI and Excel export."""
    status: str
    objective_value: float
    solve_time_seconds: float
    fleet: List[VehicleSpec]
    system_params: SystemConstraintParams
    cycle_dates: CycleDateConfig
    driver_profiles: List[DriverProfile]
    assignments: List[AssignmentRecord]
    grid_lookup: Dict[Tuple[int, str, str], str]
    driver_lookup: Dict[Tuple[str, int], Tuple[str, str]]
    config: SolverConfig

    @property
    def active_vehicle_ids(self) -> List[str]:
        return [v.vehicle_id for v in self.fleet if v.is_active]

    @property
    def all_vehicle_ids(self) -> List[str]:
        return [v.vehicle_id for v in self.fleet]

# --- Merged via refactoring_blueprint.txt ---
TIME_OFF_PARTNER_KEY: str = "TIME OFF (PTO)"

GIVE_SHIFT_PARTNER_KEY: str = "GIVE SHIFT TO TEAMMATE"

SEAT_1_SUFFIX: str = " (Seat 1)"

SEAT_2_SUFFIX: str = " (Seat 2)"

MAX_CONSECUTIVE_DAYS_LIMIT: int = 6

SHIFT_TIME_WINDOWS: Dict[str, Tuple[str, str, str]] = {
    "Morning": ("060000", "150000", "6:00 AM – 3:00 PM"),
    "Afternoon": ("143000", "233000", "2:30 PM – 11:30 PM"),
}

def _normalize_crew_size(val: Any) -> int:
    """Coerces a vehicle crew size value into `1` (Solo) or `2` (2-Person Crew)."""
    try:
        return 2 if int(val) >= 2 else 1
    except Exception:
        return 1

def _get_vehicle_crew_size_map() -> Dict[str, int]:
    """Returns the active `vehicle_id -> crew_size (1 or 2)` map from session state."""
    raw = st.session_state.get("vehicle_crew_sizes", {})
    out: Dict[str, int] = {v_id: 1 for v_id in ALL_VEHICLES}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k:
                out[str(k).strip()] = _normalize_crew_size(v)
    for v_spec in st.session_state.get("fleet", []):
        if hasattr(v_spec, "_crew_size_override") and getattr(v_spec, "_crew_size_override") in (1, 2):
            out[v_spec.vehicle_id] = int(getattr(v_spec, "_crew_size_override"))
    return out

def _get_driver_two_person_qualified_map() -> Dict[str, bool]:
    """Returns the active `driver_name -> two_person_qualified (bool)` map from session state."""
    raw = st.session_state.get("driver_two_person_qualified", {})
    out: Dict[str, bool] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k:
                out[str(k).strip()] = bool(v)
    for d_prof in st.session_state.get("drivers", []):
        if hasattr(d_prof, "_two_person_qualified_override"):
            out[d_prof.name] = bool(getattr(d_prof, "_two_person_qualified_override"))
        elif d_prof.name not in out:
            out[d_prof.name] = False
    return out

def _set_vehicle_crew_size_attr(v_spec: VehicleSpec, crew_size: int) -> VehicleSpec:
    """Attaches `crew_size` (`1` or `2`) onto a `VehicleSpec` instance without breaking dataclass init."""
    c_val = _normalize_crew_size(crew_size)
    try:
        object.__setattr__(v_spec, "_crew_size_override", c_val)
    except Exception:
        pass
    return v_spec

def _get_vehicle_crew_size(
    vehicle_or_id: Any,
    result: Optional[ScheduleResult] = None,
    crew_sizes_override: Optional[Dict[str, int]] = None,
) -> int:
    """Resolves `crew_size` (`1` or `2`) for a `VehicleSpec` or `vehicle_id` string."""
    if hasattr(vehicle_or_id, "_crew_size_override"):
        val = getattr(vehicle_or_id, "_crew_size_override", None)
        if val in (1, 2):
            return int(val)
    v_id = (
        str(vehicle_or_id.vehicle_id).strip()
        if hasattr(vehicle_or_id, "vehicle_id")
        else str(vehicle_or_id or "").strip()
    )
    if not v_id:
        return 1
    if crew_sizes_override and v_id in crew_sizes_override:
        return _normalize_crew_size(crew_sizes_override[v_id])
    if result is not None:
        for v_item in getattr(result, "fleet", []):
            if v_item.vehicle_id == v_id and hasattr(v_item, "_crew_size_override"):
                return _normalize_crew_size(getattr(v_item, "_crew_size_override", 1))
        for (_, g_vid, g_shf) in getattr(result, "grid_lookup", {}).keys():
            if g_vid == v_id and str(g_shf).endswith(SEAT_2_SUFFIX):
                return 2
    return _normalize_crew_size(_get_vehicle_crew_size_map().get(v_id, 1))

def _set_driver_qualified_attr(d_prof: DriverProfile, qualified: bool) -> DriverProfile:
    """Attaches `two_person_qualified` (`bool`) onto a `DriverProfile` instance."""
    q_val = bool(qualified)
    try:
        object.__setattr__(d_prof, "_two_person_qualified_override", q_val)
    except Exception:
        pass
    return d_prof

def _is_driver_two_person_qualified(
    driver_or_name: Any,
    result: Optional[ScheduleResult] = None,
    qualified_map_override: Optional[Dict[str, bool]] = None,
) -> bool:
    """Resolves `two_person_qualified` (`bool`) for a `DriverProfile` or `driver_name` string."""
    if hasattr(driver_or_name, "_two_person_qualified_override"):
        return bool(getattr(driver_or_name, "_two_person_qualified_override", False))
    d_name = (
        str(driver_or_name.name).strip()
        if hasattr(driver_or_name, "name")
        else normalize_driver_name(str(driver_or_name or ""))
    )
    if not d_name:
        return False
    if qualified_map_override and d_name in qualified_map_override:
        return bool(qualified_map_override[d_name])
    if result is not None:
        for d_item in getattr(result, "driver_profiles", []):
            if d_item.name.lower() == d_name.lower() and hasattr(d_item, "_two_person_qualified_override"):
                return bool(getattr(d_item, "_two_person_qualified_override", False))
    q_map = _get_driver_two_person_qualified_map()
    if d_name in q_map:
        return bool(q_map[d_name])
    for k, v in q_map.items():
        if k.lower() == d_name.lower():
            return bool(v)
    return False


ShiftAssignment = AssignmentRecord

def _shift_key_for_seat(base_shift: str, seat_idx: int = 1) -> str:
    """Returns `'Morning'` / `'Afternoon'` for Seat 1 and `'Morning (Seat 2)'` / `'Afternoon (Seat 2)'` for Seat 2."""
    clean_base = normalize_raw_shift(base_shift)
    return f"{clean_base}{SEAT_2_SUFFIX}" if int(seat_idx) == 2 else clean_base

def _parse_shift_and_seat(raw_shift_str: Optional[str]) -> Tuple[str, int]:
    """
    Parses a shift string (e.g. `'Morning'`, `'Morning (Seat 2)'`, `'Afternoon Shift (Seat 2)'`)
    into `(base_shift, seat_idx)` where `base_shift in ('Morning', 'Afternoon')` and `seat_idx in (1, 2)`.
    """
    s_txt = str(raw_shift_str or "").strip()
    base_shf = normalize_raw_shift(s_txt)
    if re.search(r"seat\s*2", s_txt, flags=re.IGNORECASE):
        return base_shf, 2
    return base_shf, 1

def _normalize_shift_preserving_seat(raw_shift_str: Optional[str]) -> str:
    """Normalizes a shift label while preserving `(Seat 2)` composite key when present."""
    base_shf, seat_idx = _parse_shift_and_seat(raw_shift_str)
    return _shift_key_for_seat(base_shf, seat_idx)

def _is_open_or_unassigned_cell(occ_val: Optional[str]) -> bool:
    """Returns True if a grid cell occupant string represents an open or unassigned shift slot."""
    s = str(occ_val or "").strip()
    if not s:
        return True
    s_up = s.upper()
    return (
        s_up.startswith("OPEN")
        or s_up.startswith("UNASSIGNED")
        or s in ("—", "OFF", "★ OPEN SHIFT", "★ OPEN SEAT")
    )

def _get_co_driver_on_slot(
    result: ScheduleResult,
    driver_name: str,
    day_idx: int,
) -> Optional[str]:
    """
    If `driver_name` is scheduled on a 2-person crew vehicle on `day_idx`, returns their
    co-driver's name (e.g. `'Alex'`) or `'★ OPEN SEAT'` if the partner seat is unfilled.
    Returns `None` if `driver_name` is OFF or assigned to a solo (`Crew Size = 1`) vehicle.
    """
    norm_drv = normalize_driver_name(driver_name)
    shf, veh = result.driver_lookup.get((norm_drv, day_idx), ("OFF", "—"))
    if shf == "OFF" or veh in ("—", "GROUNDED"):
        return None
    base_shf = normalize_raw_shift(shf)
    v_id = str(veh).strip()
    c_size = _get_vehicle_crew_size(v_id, result=result)
    seat2_key = (day_idx, v_id, f"{base_shf}{SEAT_2_SUFFIX}")
    if c_size < 2 and seat2_key not in result.grid_lookup:
        return None

    occ1 = str(result.grid_lookup.get((day_idx, v_id, base_shf), OPEN_SHIFT_LABEL)).strip()
    occ2 = str(result.grid_lookup.get(seat2_key, OPEN_SHIFT_LABEL)).strip()
    if occ1.lower() == norm_drv.lower():
        partner_raw = occ2
    elif occ2.lower() == norm_drv.lower():
        partner_raw = occ1
    else:
        partner_raw = occ2 if not _is_open_or_unassigned_cell(occ2) else occ1

    if partner_raw == "GROUNDED":
        return None
    if _is_open_or_unassigned_cell(partner_raw):
        return "★ OPEN SEAT"
    return partner_raw

def _get_driver_exact_seat_key_on_day(
    result: ScheduleResult,
    driver_name: str,
    day_idx: int,
) -> Optional[Tuple[str, str, int]]:
    """
    Finds `(exact_shift_key, vehicle_id, seat_idx)` for `driver_name` on `day_idx` in `result.grid_lookup`.
    """
    norm_drv = normalize_driver_name(driver_name)
    for (t_k, v_k, s_k), occ_k in result.grid_lookup.items():
        if t_k == day_idx and str(occ_k).strip().lower() == norm_drv.lower():
            _, seat_num = _parse_shift_and_seat(s_k)
            return (_normalize_shift_preserving_seat(s_k), v_k, seat_num)
    shf, veh = result.driver_lookup.get((norm_drv, day_idx), ("OFF", "—"))
    if shf != "OFF" and veh not in ("—", "GROUNDED"):
        return (normalize_raw_shift(shf), veh, 1)
    return None
# --- Call-Out Status Helpers (Append to bottom of src/models.py) ---
CALLED_OUT_PREFIX: str = "CALLED OUT: "


def _is_called_out_cell(occ_val: Optional[str]) -> bool:
    """Returns True if a grid cell occupant string represents a shift marked as Called Out."""
    s = str(occ_val or "").strip().upper()
    return s.startswith("CALLED OUT:") or s.startswith("🚨 CALLED OUT:")


def _extract_called_out_driver(occ_val: Optional[str]) -> str:
    """Extracts the normalized driver name from a `'CALLED OUT: <Driver>'` cell string."""
    s = str(occ_val or "").strip()
    if ":" in s and ("called out" in s.lower()):
        raw_drv = s.split(":", 1)[1].strip()
        return normalize_driver_name(raw_drv)
    return ""


def _format_called_out_cell(driver_name: str) -> str:
    """Formats a canonical grid cell occupant token for a driver who called out."""
    return f"{CALLED_OUT_PREFIX}{normalize_driver_name(driver_name)}"


def is_synthetic_slot_status(occ_val: Optional[str]) -> bool:
    """
    Returns True if `occ_val` is a synthetic slot status rather than a foreign-key driver name
    in `driver_profiles` (e.g., 'TIME OFF (PTO)', 'GROUNDED', 'OPEN (Unfilled)', 'CALLED OUT: ...').
    """
    if not occ_val:
        return True
    s = str(occ_val).strip()
    s_up = s.upper()
    return (
        s_up == TIME_OFF_PARTNER_KEY.upper()
        or s_up in {"GROUNDED", "—", "OFF", "PTO", "TIME OFF"}
        or "TIME OFF" in s_up
        or _is_open_or_unassigned_cell(s)
        or _is_called_out_cell(s)
        or is_open_shift_entity(s)
    )
