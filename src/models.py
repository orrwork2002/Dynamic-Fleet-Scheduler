"""Domain models for the Fleet Hub 7-Vehicle, 18-Driver Availability-Prioritized Scheduling Engine."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import streamlit as st

logger = logging.getLogger(__name__)

HUB_TIMEZONE: str = "America/Los_Angeles"
ALL_VEHICLES: list[str] = ["101", "102", "107", "103", "104", "105", "106"]
OPEN_SHIFTS_KEY: str = "OPEN SHIFTS"
OPEN_SHIFT_LABEL: str = "OPEN (Unfilled)"
DEFAULT_DRIVER_EMAIL_DOMAIN: str = "example.com"


def get_default_driver_email_domain() -> str:
    """Returns the fallback driver email domain from `DEFAULT_DRIVER_EMAIL_DOMAIN` (default `example.com`)."""
    raw = (
        os.environ.get("DEFAULT_DRIVER_EMAIL_DOMAIN", "")
        .strip()
        .lstrip("@")
        .strip()
        .lower()
    )
    return raw or DEFAULT_DRIVER_EMAIL_DOMAIN


DRIVER_EMAILS: dict[str, str] = {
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
    "Avery": "avery@example.com",
    "Reese": "reese@example.com",
    "Quinn": "quinn@example.com",
    "Dakota": "dakota@example.com",
    "Harper": "harper@example.com",
    "Logan": "logan@example.com",
    "Peyton": "peyton@example.com",
    "Kendall": "kendall@example.com",
}

DRIVER_NAME_ALIASES: dict[str, str] = {
    # Synthetic demo roster aliases (preserved for synthetic fixtures)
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


def is_open_shift_entity(name: str | None) -> bool:
    """Returns True if `name` represents `OPEN SHIFTS` or an unassigned/open token."""
    if not name:
        return False
    u = name.strip().upper()
    return (
        u == OPEN_SHIFTS_KEY
        or u
        in {
            "OPEN",
            "OPEN SHIFT",
            "OPEN SLOT",
            "OPEN SLOTS",
            "OPEN (UNFILLED)",
            "UNASSIGNED",
        }
        or u.startswith("OPEN ")
    )


def normalize_driver_name(raw_name: str | None) -> str:
    """Normalizes driver name aliases (e.g. 'Avry' -> 'Avery') while preserving 'OPEN SHIFTS'."""
    if not raw_name:
        return ""
    cleaned = raw_name.strip()
    if is_open_shift_entity(cleaned):
        return OPEN_SHIFTS_KEY
    return DRIVER_NAME_ALIASES.get(cleaned.lower(), cleaned)


def parse_shift_label(shift_str: str | None) -> str | None:
    """Maps a shift label to `'Morning'` or `'Afternoon'`, returning `None` if unrecognized."""
    if not shift_str:
        return None
    low = shift_str.strip().lower()
    if not low:
        return None
    has_morning = "morning" in low
    has_afternoon = "afternoon" in low
    if has_morning and not has_afternoon:
        return "Morning"
    if has_afternoon and not has_morning:
        return "Afternoon"
    return None


def normalize_raw_shift(shift_str: str | None, *, strict: bool = False) -> str:
    """
    Maps UI shift labels like `'Morning Shift'` or `'Afternoon Shift'` to `'Morning'` or `'Afternoon'`.

    When `strict=True`, raises `ValueError` for empty or unrecognized labels instead of defaulting
    to `'Afternoon'` (default `strict=False` preserves legacy caller compatibility).
    """
    parsed = parse_shift_label(shift_str)
    if parsed is not None:
        return parsed
    if strict:
        raise ValueError(f"Unrecognized shift label: {shift_str!r}")
    return "Afternoon"


WEEKDAY_NAMES: list[str] = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]


def _ordinal(n: int) -> str:
    if 11 <= (n % 100) <= 13:
        return f"{n}th"
    return f"{n}" + {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def generate_day_labels(
    start_date: date, cycle_length_days: int = 14
) -> list[tuple[int, int, str, str]]:
    """Dynamically generates (day_idx, week_num, short_label, iso_date) from any start_date."""
    labels: list[tuple[int, int, str, str]] = []
    for i in range(cycle_length_days):
        cur = start_date + timedelta(days=i)
        wk = (i // 7) + 1
        short_lbl = f"{cur.strftime('%a')} {_ordinal(cur.day)}"
        labels.append((i, wk, short_lbl, cur.isoformat()))
    return labels


def get_hub_today(tz_name: str = HUB_TIMEZONE) -> date:
    """Returns today's calendar date in the Fleet Hub timezone (America/Los_Angeles)."""
    try:
        return datetime.now(ZoneInfo(tz_name)).date()
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        logger.warning(
            "Invalid hub timezone %r; falling back to local date.today(): %s",
            tz_name,
            exc,
        )
        return date.today()


@dataclass
class VehicleSpec:
    """Section 1: Active Fleet & Shift Capacity Engine vehicle specification."""

    vehicle_id: str
    status: str  # "Active" or "Grounded"
    shifts_per_day: int = 2
    grounded_from_day_idx: int | None = None
    crew_size: int = 1

    def __post_init__(self) -> None:
        self.crew_size = _normalize_crew_size(self.crew_size)

    @property
    def is_active(self) -> bool:
        return self.status.strip().lower() == "active"

    def is_active_on_day(self, day_idx: int) -> bool:
        """Returns True if the vehicle is active on a specific day_idx (0..13)."""
        if self.is_active:
            return True
        return (
            self.grounded_from_day_idx is not None
            and day_idx < self.grounded_from_day_idx
        )

    @property
    def shifts_per_week(self) -> int:
        return sum(self.shifts_per_day for d in range(7) if self.is_active_on_day(d))

    @property
    def two_week_shift_demand(self) -> int:
        base_dem = sum(
            self.shifts_per_day for d in range(14) if self.is_active_on_day(d)
        )
        return base_dem * _normalize_crew_size(self.crew_size)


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
    def day_labels(self) -> list[tuple[int, int, str, str]]:
        return generate_day_labels(self.week1_start, self.cycle_length_days)

    @property
    def window_summary(self) -> str:
        return f"{self.week1_start.strftime('%b %d, %Y')} – {self.week2_end.strftime('%b %d, %Y')}"


@dataclass
class DriverProfile:
    """Section 4: Driver Roster, Day-by-Day Availability, Custom Rules & Priority Shift Allocator."""

    name: str
    shift_type: str  # "Morning" or "Afternoon"
    status: str  # "Active" or "Inactive"
    avail_days_per_wk: int  # Automatically synced with len(available_weekdays)
    min_wkly: int  # Minimum shifts/week (e.g. 3)
    max_wkly: int  # Maximum shifts/week (e.g. 3, 4, or 5)
    target_2wk: int  # 2-Week Target shifts (e.g. 6, 7, 8, or 9)
    target_w1: int  # Week 1 Target shifts
    target_w2: int  # Week 2 Target shifts
    preferred_vehicles: list[str] = field(default_factory=list)
    available_weekdays: list[int] = field(default_factory=lambda: [0, 1, 2, 3, 4, 5, 6])
    unavailable_days: list[int] = field(default_factory=list)
    require_consecutive_days: bool = False
    min_weekend_days_off: int = 0
    max_consecutive_days: int = 5
    priority_boost: bool = False
    previous_cycle_shifts: int = 8
    last_30_days_shifts: int = 16
    custom_notes: str = ""
    two_person_qualified: bool = False
    is_fill_in: bool = False
    hard_min_wkly: int = 2

    def __post_init__(self) -> None:
        self.two_person_qualified = bool(self.two_person_qualified)
        self.is_fill_in = bool(self.is_fill_in)
        try:
            min_wkly_clamped = max(0, int(self.min_wkly))
        except (TypeError, ValueError):
            min_wkly_clamped = 0
        if self.hard_min_wkly is None:
            raw_hard_min = 2
        else:
            try:
                raw_hard_min = int(self.hard_min_wkly)
            except (TypeError, ValueError):
                raw_hard_min = 2
        self.hard_min_wkly = max(0, min(raw_hard_min, min_wkly_clamped))

    @property
    def available_weekdays_label(self) -> str:
        return ", ".join(
            WEEKDAY_NAMES[i] for i in sorted(self.available_weekdays) if 0 <= i <= 6
        )


DEFAULT_SOLVER_WORKERS_CAP: int = 4


def is_schedule_consistency_env_enabled() -> bool:
    """Returns True ONLY when `SCHEDULE_CONSISTENCY_ENABLED` is explicitly truthy (default False)."""
    raw = os.environ.get("SCHEDULE_CONSISTENCY_ENABLED", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def is_schedule_consistency_kill_switched() -> bool:
    """Returns True when `SCHEDULE_CONSISTENCY_ENABLED` is explicitly falsy (emergency kill switch)."""
    raw = os.environ.get("SCHEDULE_CONSISTENCY_ENABLED", "").strip().lower()
    return raw in {"0", "false", "no", "off"}


def get_solver_num_workers_limit() -> int:
    """Returns the upper bound on CP-SAT search workers from `SOLVER_NUM_WORKERS` or a laptop-safe CPU cap."""
    raw_env = os.environ.get("SOLVER_NUM_WORKERS", "").strip()
    if raw_env:
        try:
            parsed = int(raw_env)
            if parsed >= 1:
                return parsed
        except ValueError:
            pass
    return max(1, min(os.cpu_count() or 2, DEFAULT_SOLVER_WORKERS_CAP))


@dataclass
class SolverConfig:
    """Execution and penalty weight settings for Google OR-Tools CP-SAT."""

    time_limit_seconds: float = 15.0
    num_search_workers: int = field(default_factory=get_solver_num_workers_limit)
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
    use_rank_priority_mode: bool = True
    weight_tier2_soft_max_excess: int = 180000
    weight_hard_floor_shortfall: int = 80000
    weight_soft_min_shortfall: int = 35000
    weight_rank_priority_bonus: int = 4000
    enable_schedule_consistency: bool = False

    def __post_init__(self) -> None:
        worker_limit = get_solver_num_workers_limit()
        try:
            requested = int(self.num_search_workers)
        except (TypeError, ValueError):
            requested = worker_limit
        self.num_search_workers = max(1, min(requested, worker_limit))
        self.use_rank_priority_mode = bool(self.use_rank_priority_mode)
        self.enable_schedule_consistency = bool(self.enable_schedule_consistency)
        for attr, default_val in (
            ("weight_tier2_soft_max_excess", 180000),
            ("weight_hard_floor_shortfall", 80000),
            ("weight_soft_min_shortfall", 35000),
            ("weight_rank_priority_bonus", 4000),
        ):
            try:
                coerced = int(getattr(self, attr))
            except (TypeError, ValueError):
                coerced = default_val
            setattr(self, attr, max(0, coerced))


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
    driver_shift_counts: dict[str, int]
    driver_targets: dict[str, int]
    grid_lookup_serialized: dict[str, str]
    notes: str = ""


@dataclass
class ScheduleResult:
    """Container for solver output, Control Panel metrics, and structured views for UI and Excel export."""

    status: str
    objective_value: float
    solve_time_seconds: float
    fleet: list[VehicleSpec]
    system_params: SystemConstraintParams
    cycle_dates: CycleDateConfig
    driver_profiles: list[DriverProfile]
    assignments: list[AssignmentRecord]
    grid_lookup: dict[tuple[int, str, str], str]
    driver_lookup: dict[tuple[str, int], tuple[str, str]]
    config: SolverConfig
    consistency_diagnostics: Any | None = None

    @property
    def active_vehicle_ids(self) -> list[str]:
        return [v.vehicle_id for v in self.fleet if v.is_active]

    @property
    def all_vehicle_ids(self) -> list[str]:
        return [v.vehicle_id for v in self.fleet]


# --- Merged via refactoring_blueprint.txt ---
TIME_OFF_PARTNER_KEY: str = "TIME OFF (PTO)"

GIVE_SHIFT_PARTNER_KEY: str = "GIVE SHIFT TO TEAMMATE"

SEAT_1_SUFFIX: str = " (Seat 1)"

SEAT_2_SUFFIX: str = " (Seat 2)"

MAX_CONSECUTIVE_DAYS_LIMIT: int = 6

SHIFT_TIME_WINDOWS: dict[str, tuple[str, str, str]] = {
    "Morning": ("060000", "150000", "6:00 AM – 3:00 PM"),
    "Afternoon": ("143000", "233000", "2:30 PM – 11:30 PM"),
}


def _normalize_crew_size(val: Any) -> int:
    """Coerces a vehicle crew size value into `1` (Solo) or `2` (2-Person Crew)."""
    try:
        return 2 if int(val) >= 2 else 1
    except (TypeError, ValueError):
        return 1


def _get_vehicle_crew_size_map() -> dict[str, int]:
    """Returns the active `vehicle_id -> crew_size (1 or 2)` map from session state."""
    raw = st.session_state.get("vehicle_crew_sizes", {})
    out: dict[str, int] = {v_id: 1 for v_id in ALL_VEHICLES}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k:
                out[str(k).strip()] = _normalize_crew_size(v)
    for v_spec in st.session_state.get("fleet", []):
        if isinstance(v_spec, VehicleSpec):
            out[v_spec.vehicle_id] = _normalize_crew_size(v_spec.crew_size)
    return out


def _get_driver_two_person_qualified_map() -> dict[str, bool]:
    """Returns the active `driver_name -> two_person_qualified (bool)` map from session state."""
    raw = st.session_state.get("driver_two_person_qualified", {})
    out: dict[str, bool] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k:
                out[str(k).strip()] = bool(v)
    for d_prof in st.session_state.get("drivers", []):
        if isinstance(d_prof, DriverProfile):
            out[d_prof.name] = bool(d_prof.two_person_qualified)
    return out


def _set_vehicle_crew_size_attr(v_spec: VehicleSpec, crew_size: int) -> VehicleSpec:
    """Sets normalized `crew_size` (`1` or `2`) on a `VehicleSpec` instance."""
    v_spec.crew_size = _normalize_crew_size(crew_size)
    return v_spec


def _get_vehicle_crew_size(
    vehicle_or_id: Any,
    result: ScheduleResult | None = None,
    crew_sizes_override: dict[str, int] | None = None,
) -> int:
    """Resolves `crew_size` (`1` or `2`) for a `VehicleSpec` or `vehicle_id` string."""
    v_id = (
        str(vehicle_or_id.vehicle_id).strip()
        if hasattr(vehicle_or_id, "vehicle_id")
        else str(vehicle_or_id or "").strip()
    )
    if crew_sizes_override is not None and v_id and v_id in crew_sizes_override:
        return _normalize_crew_size(crew_sizes_override[v_id])
    if isinstance(vehicle_or_id, VehicleSpec):
        return _normalize_crew_size(vehicle_or_id.crew_size)
    if hasattr(vehicle_or_id, "_crew_size_override"):
        override_val = vehicle_or_id._crew_size_override
        if override_val in (1, 2):
            return int(override_val)
    if not v_id:
        return 1
    if result is not None:
        matched_vehicle: VehicleSpec | None = None
        for v_item in getattr(result, "fleet", []):
            if v_item.vehicle_id == v_id:
                matched_vehicle = v_item
                if _normalize_crew_size(v_item.crew_size) == 2:
                    return 2
        for _, g_vid, g_shf in getattr(result, "grid_lookup", {}):
            if g_vid == v_id and str(g_shf).endswith(SEAT_2_SUFFIX):
                return 2
        if matched_vehicle is not None:
            return _normalize_crew_size(matched_vehicle.crew_size)
    return _normalize_crew_size(_get_vehicle_crew_size_map().get(v_id, 1))


def _set_driver_qualified_attr(d_prof: DriverProfile, qualified: bool) -> DriverProfile:
    """Sets `two_person_qualified` (`bool`) on a `DriverProfile` instance."""
    d_prof.two_person_qualified = bool(qualified)
    return d_prof


def _is_driver_two_person_qualified(
    driver_or_name: Any,
    result: ScheduleResult | None = None,
    qualified_map_override: dict[str, bool] | None = None,
) -> bool:
    """Resolves `two_person_qualified` (`bool`) for a `DriverProfile` or `driver_name` string."""
    d_name = (
        str(driver_or_name.name).strip()
        if hasattr(driver_or_name, "name")
        else normalize_driver_name(str(driver_or_name or ""))
    )
    if qualified_map_override is not None and d_name:
        if d_name in qualified_map_override:
            return bool(qualified_map_override[d_name])
        d_low = d_name.lower()
        for k, v in qualified_map_override.items():
            if k.lower() == d_low:
                return bool(v)
    if isinstance(driver_or_name, DriverProfile):
        return bool(driver_or_name.two_person_qualified)
    if hasattr(driver_or_name, "_two_person_qualified_override"):
        return bool(driver_or_name._two_person_qualified_override)
    if not d_name:
        return False
    if result is not None:
        for d_item in getattr(result, "driver_profiles", []):
            if d_item.name.lower() == d_name.lower():
                return bool(d_item.two_person_qualified)
    q_map = _get_driver_two_person_qualified_map()
    if d_name in q_map:
        return bool(q_map[d_name])
    d_low = d_name.lower()
    for k, v in q_map.items():
        if k.lower() == d_low:
            return bool(v)
    return False


def _set_driver_fill_in_attr(d_prof: DriverProfile, is_fill_in: bool) -> DriverProfile:
    """Sets pure `is_fill_in` (`bool`) on a `DriverProfile` instance."""
    d_prof.is_fill_in = bool(is_fill_in)
    return d_prof


def _is_driver_fill_in(
    driver_or_name: Any,
    result: ScheduleResult | None = None,
    fill_in_map_override: dict[str, bool] | None = None,
) -> bool:
    """Purely resolves `is_fill_in` (`bool`) for a `DriverProfile` or `driver_name` string without reading session state."""
    d_name = (
        str(driver_or_name.name).strip()
        if hasattr(driver_or_name, "name")
        else normalize_driver_name(str(driver_or_name or ""))
    )
    if fill_in_map_override is not None and d_name:
        if d_name in fill_in_map_override:
            return bool(fill_in_map_override[d_name])
        d_low = d_name.lower()
        for k, v in fill_in_map_override.items():
            if k.lower() == d_low:
                return bool(v)
    if isinstance(driver_or_name, DriverProfile):
        return bool(driver_or_name.is_fill_in)
    if hasattr(driver_or_name, "_fill_in_override"):
        return bool(driver_or_name._fill_in_override)
    if not d_name:
        return False
    if result is not None:
        for d_item in getattr(result, "driver_profiles", []):
            if d_item.name.lower() == d_name.lower():
                return bool(d_item.is_fill_in)
    return False


ShiftAssignment = AssignmentRecord


def _shift_key_for_seat(base_shift: str, seat_idx: int = 1) -> str:
    """Returns `'Morning'` / `'Afternoon'` for Seat 1 and `'Morning (Seat 2)'` / `'Afternoon (Seat 2)'` for Seat 2."""
    clean_base = normalize_raw_shift(base_shift)
    return f"{clean_base}{SEAT_2_SUFFIX}" if int(seat_idx) == 2 else clean_base


def _parse_shift_and_seat(raw_shift_str: str | None) -> tuple[str, int]:
    """
    Parses a shift string (e.g. `'Morning'`, `'Morning (Seat 2)'`, `'Afternoon Shift (Seat 2)'`)
    into `(base_shift, seat_idx)` where `base_shift in ('Morning', 'Afternoon')` and `seat_idx in (1, 2)`.
    """
    s_txt = str(raw_shift_str or "").strip()
    base_shf = normalize_raw_shift(s_txt)
    if re.search(r"seat\s*2", s_txt, flags=re.IGNORECASE):
        return base_shf, 2
    return base_shf, 1


def _normalize_shift_preserving_seat(raw_shift_str: str | None) -> str:
    """Normalizes a shift label while preserving `(Seat 2)` composite key when present."""
    base_shf, seat_idx = _parse_shift_and_seat(raw_shift_str)
    return _shift_key_for_seat(base_shf, seat_idx)


def _is_open_or_unassigned_cell(occ_val: str | None) -> bool:
    """Returns True if a grid cell occupant string represents an open or unassigned shift slot."""
    s = str(occ_val or "").strip()
    if not s:
        return True
    s_up = s.upper()
    return s_up.startswith(("OPEN", "UNASSIGNED")) or s in (
        "—",
        "OFF",
        "★ OPEN SHIFT",
        "★ OPEN SEAT",
    )


def _get_co_driver_on_slot(
    result: ScheduleResult,
    driver_name: str,
    day_idx: int,
    *,
    mask_callout_names: bool = True,
    verified_driver_name: str | None = None,
) -> str | None:
    """
    If `driver_name` is scheduled on a 2-person crew vehicle on `day_idx`, returns their
    co-driver's name (e.g. `'Alex'`) or `'★ OPEN SEAT'` if the partner seat is unfilled.
    Returns `None` if `driver_name` is OFF or assigned to a solo (`Crew Size = 1`) vehicle.

    When `mask_callout_names=True` (default), a called-out partner cell is redacted to
    `'🚨 CALLED OUT'` unless `verified_driver_name` matches the called-out driver (PIN-verified
    self). Pass `mask_callout_names=False` only for authenticated Dispatch Manager views.
    """
    norm_drv = normalize_driver_name(driver_name)
    shf, veh = result.driver_lookup.get((norm_drv, day_idx), ("OFF", "—"))
    if not is_worked_driver_lookup_entry(shf, veh):
        return None
    base_shf = normalize_raw_shift(shf)
    v_id = str(veh).strip()
    c_size = _get_vehicle_crew_size(v_id, result=result)
    seat2_key = (day_idx, v_id, f"{base_shf}{SEAT_2_SUFFIX}")
    if c_size < 2 and seat2_key not in result.grid_lookup:
        return None

    occ1 = str(
        result.grid_lookup.get((day_idx, v_id, base_shf), OPEN_SHIFT_LABEL)
    ).strip()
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
    if _is_called_out_cell(partner_raw):
        if not mask_callout_names:
            return partner_raw
        co_drv = _extract_called_out_driver(partner_raw).strip()
        if (
            verified_driver_name
            and co_drv
            and co_drv.lower()
            == normalize_driver_name(verified_driver_name).strip().lower()
        ):
            return partner_raw
        return "🚨 CALLED OUT"
    return partner_raw


def _get_driver_exact_seat_key_on_day(
    result: ScheduleResult,
    driver_name: str,
    day_idx: int,
) -> tuple[str, str, int] | None:
    """
    Finds `(exact_shift_key, vehicle_id, seat_idx)` for `driver_name` on `day_idx` in `result.grid_lookup`.
    """
    norm_drv = normalize_driver_name(driver_name)
    for (t_k, v_k, s_k), occ_k in result.grid_lookup.items():
        if t_k == day_idx and str(occ_k).strip().lower() == norm_drv.lower():
            _, seat_num = _parse_shift_and_seat(s_k)
            return (_normalize_shift_preserving_seat(s_k), v_k, seat_num)
    shf, veh = result.driver_lookup.get((norm_drv, day_idx), ("OFF", "—"))
    if is_worked_driver_lookup_entry(shf, veh):
        return (normalize_raw_shift(shf), veh, 1)
    return None


# --- Call-Out Status Helpers (Append to bottom of src/models.py) ---
CALLED_OUT_PREFIX: str = "CALLED OUT: "


def _is_called_out_label(val: str | None) -> bool:
    """Returns True if a grid cell or driver_lookup label represents a Called Out status."""
    s = str(val or "").strip().upper()
    return s in {"CALLED OUT", "🚨 CALLED OUT"} or s.startswith(
        ("CALLED OUT:", "CALLED OUT (", "🚨 CALLED OUT:", "🚨 CALLED OUT (")
    )


def _is_called_out_cell(occ_val: str | None) -> bool:
    """Returns True if a grid cell occupant string represents a shift marked as Called Out."""
    return _is_called_out_label(occ_val)


def is_worked_driver_lookup_entry(
    shift_or_entry: str | tuple[str, str] | list[str] | None,
    vehicle: str | None = None,
) -> bool:
    """
    Returns True if a `driver_lookup[(driver, day_idx)]` entry represents an actual worked shift.

    Accepts `(shift, vehicle)` as two args, a 2-item `(shift, vehicle)` tuple/list, or a standalone
    shift label. Excludes `'OFF'`, `'GROUNDED'`, open/unassigned/PTO tokens, and both
    `'CALLED OUT: ...'` and `'CALLED OUT (...)'` forms.
    """
    if shift_or_entry is None:
        return False
    if isinstance(shift_or_entry, (tuple, list)):
        if len(shift_or_entry) < 2:
            return False
        shift_val = shift_or_entry[0]
        veh_val: str | None = shift_or_entry[1] if vehicle is None else vehicle
    else:
        shift_val = shift_or_entry
        veh_val = vehicle

    shf = str(shift_val or "").strip()
    if not shf or _is_called_out_label(shf) or is_synthetic_slot_status(shf):
        return False

    if veh_val is not None:
        veh = str(veh_val).strip()
        if (
            not veh
            or veh.upper() in {"—", "-", "GROUNDED", "OFF"}
            or _is_called_out_label(veh)
            or _is_open_or_unassigned_cell(veh)
        ):
            return False

    return True


def _extract_called_out_driver(occ_val: str | None) -> str:
    """Extracts the normalized driver name from a `'CALLED OUT: <Driver>'` cell string."""
    s = str(occ_val or "").strip()
    if ":" in s and ("called out" in s.lower()):
        raw_drv = s.split(":", 1)[1].strip()
        return normalize_driver_name(raw_drv)
    return ""


def _format_called_out_cell(driver_name: str) -> str:
    """Formats a canonical grid cell occupant token for a driver who called out."""
    return f"{CALLED_OUT_PREFIX}{normalize_driver_name(driver_name)}"


def is_synthetic_slot_status(occ_val: str | None) -> bool:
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
