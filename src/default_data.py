"""Baseline Seattle Hub 7-vehicle fleet, 18-driver roster, and verified Control Panel schedule."""

from datetime import date
from typing import Dict, List, Tuple
from src.models import (
    AssignmentRecord,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    generate_day_labels,
)

ALL_VEHICLES: List[str] = ["731", "766", "745", "753", "758", "730", "763"]
ACTIVE_VEHICLES: List[str] = ["731", "766", "745", "753", "758"]
GROUNDED_VEHICLES: List[str] = ["730", "763"]
SHIFTS: List[str] = ["Morning", "Afternoon"]

DAY_LABELS: List[Tuple[int, int, str, str]] = generate_day_labels(date(2026, 10, 25), 14)


def get_default_fleet() -> List[VehicleSpec]:
    """Returns Section 1: Active Fleet & Shift Capacity Engine (7 vehicles: 5 Active, 2 Grounded)."""
    return [
        VehicleSpec(vehicle_id="731", status="Active", shifts_per_day=2),
        VehicleSpec(vehicle_id="766", status="Active", shifts_per_day=2),
        VehicleSpec(vehicle_id="745", status="Active", shifts_per_day=2),
        VehicleSpec(vehicle_id="753", status="Active", shifts_per_day=2),
        VehicleSpec(vehicle_id="758", status="Active", shifts_per_day=2),
        VehicleSpec(vehicle_id="730", status="Grounded", shifts_per_day=2),
        VehicleSpec(vehicle_id="763", status="Grounded", shifts_per_day=2),
    ]


def get_default_drivers() -> List[DriverProfile]:
    """Returns Section 4: All 18 drivers (9 Morning, 9 Afternoon) with explicit day-of-week availability."""
    return [
        # --- 9 Dedicated Morning Shift Drivers ---
        DriverProfile("Alex",   "Morning",   "Active", avail_days_per_wk=7, min_wkly=3, max_wkly=5, target_2wk=8, target_w1=4, target_w2=4, preferred_vehicles=["758"], available_weekdays=[0, 1, 2, 3, 4, 5, 6], previous_cycle_shifts=8, last_30_days_shifts=18),
        DriverProfile("Taylor", "Morning",   "Active", avail_days_per_wk=5, min_wkly=3, max_wkly=5, target_2wk=7, target_w1=3, target_w2=4, preferred_vehicles=["745", "753", "766"], available_weekdays=[2, 3, 4, 5, 6], previous_cycle_shifts=7, last_30_days_shifts=15),
        DriverProfile("Jordan", "Morning",   "Active", avail_days_per_wk=5, min_wkly=3, max_wkly=5, target_2wk=7, target_w1=4, target_w2=3, preferred_vehicles=["731", "745", "766"], available_weekdays=[0, 1, 2, 4, 6], previous_cycle_shifts=7, last_30_days_shifts=16),
        DriverProfile("Morgan", "Morning",   "Active", avail_days_per_wk=6, min_wkly=3, max_wkly=5, target_2wk=8, target_w1=4, target_w2=4, preferred_vehicles=["731"], available_weekdays=[0, 1, 2, 3, 4, 5], min_weekend_days_off=1, previous_cycle_shifts=8, last_30_days_shifts=18),
        DriverProfile("Chris",  "Morning",   "Active", avail_days_per_wk=7, min_wkly=3, max_wkly=5, target_2wk=8, target_w1=4, target_w2=4, preferred_vehicles=["758", "753", "745"], available_weekdays=[0, 1, 2, 3, 4, 5, 6], previous_cycle_shifts=8, last_30_days_shifts=19),
        DriverProfile("Sam",    "Morning",   "Active", avail_days_per_wk=5, min_wkly=3, max_wkly=5, target_2wk=7, target_w1=3, target_w2=4, preferred_vehicles=["745", "766", "753", "731"], available_weekdays=[2, 3, 4, 5, 6], previous_cycle_shifts=7, last_30_days_shifts=15),
        DriverProfile("Jamie",  "Morning",   "Active", avail_days_per_wk=7, min_wkly=3, max_wkly=5, target_2wk=8, target_w1=4, target_w2=4, preferred_vehicles=["766"], available_weekdays=[0, 1, 2, 3, 4, 5, 6], previous_cycle_shifts=8, last_30_days_shifts=18),
        DriverProfile("Casey",  "Morning",   "Active", avail_days_per_wk=7, min_wkly=3, max_wkly=5, target_2wk=9, target_w1=5, target_w2=4, preferred_vehicles=["753"], available_weekdays=[0, 1, 2, 3, 4, 5, 6], priority_boost=True, previous_cycle_shifts=6, last_30_days_shifts=14, custom_notes="Only got 6 shifts last cycle; boosted priority"),
        DriverProfile("Riley",  "Morning",   "Active", avail_days_per_wk=7, min_wkly=3, max_wkly=5, target_2wk=8, target_w1=4, target_w2=4, preferred_vehicles=["731", "758", "745", "753"], available_weekdays=[0, 1, 2, 3, 4, 5, 6], previous_cycle_shifts=8, last_30_days_shifts=18),
        # --- 9 Dedicated Afternoon Shift Drivers ---
        DriverProfile("Dana",    "Afternoon", "Active", avail_days_per_wk=7, min_wkly=3, max_wkly=5, target_2wk=9, target_w1=5, target_w2=4, preferred_vehicles=["745", "731", "766"], available_weekdays=[0, 1, 2, 3, 4, 5, 6], previous_cycle_shifts=8, last_30_days_shifts=19),
        DriverProfile("Avery",   "Afternoon", "Active", avail_days_per_wk=5, min_wkly=3, max_wkly=5, target_2wk=8, target_w1=4, target_w2=4, preferred_vehicles=["766", "745", "753"], available_weekdays=[0, 1, 3, 5, 6], previous_cycle_shifts=7, last_30_days_shifts=16),
        DriverProfile("Reese",   "Afternoon", "Active", avail_days_per_wk=4, min_wkly=3, max_wkly=4, target_2wk=7, target_w1=3, target_w2=4, preferred_vehicles=["758", "731", "745"], available_weekdays=[3, 4, 5, 6], require_consecutive_days=True, min_weekend_days_off=1, previous_cycle_shifts=7, last_30_days_shifts=15, custom_notes="Wants 1 weekend day off (Sun) and consecutive working days (no gaps)"),
        DriverProfile("Quinn",   "Afternoon", "Active", avail_days_per_wk=5, min_wkly=3, max_wkly=5, target_2wk=7, target_w1=3, target_w2=4, preferred_vehicles=["753", "758"], available_weekdays=[0, 3, 4, 5, 6], previous_cycle_shifts=7, last_30_days_shifts=15),
        DriverProfile("Dakota",  "Afternoon", "Active", avail_days_per_wk=6, min_wkly=3, max_wkly=5, target_2wk=9, target_w1=5, target_w2=4, preferred_vehicles=["731", "766"], available_weekdays=[0, 1, 2, 3, 5, 6], previous_cycle_shifts=8, last_30_days_shifts=19),
        DriverProfile("Harper",  "Afternoon", "Active", avail_days_per_wk=7, min_wkly=3, max_wkly=5, target_2wk=9, target_w1=4, target_w2=5, preferred_vehicles=["758", "766"], available_weekdays=[0, 1, 2, 3, 4, 5, 6], previous_cycle_shifts=8, last_30_days_shifts=19),
        DriverProfile("Logan",   "Afternoon", "Active", avail_days_per_wk=5, min_wkly=3, max_wkly=5, target_2wk=8, target_w1=4, target_w2=4, preferred_vehicles=["753", "745"], available_weekdays=[1, 2, 3, 4, 5], require_consecutive_days=True, min_weekend_days_off=2, previous_cycle_shifts=6, last_30_days_shifts=14, priority_boost=True, custom_notes="Weekdays only, consecutive shifts"),
        DriverProfile("Peyton",  "Afternoon", "Active", avail_days_per_wk=3, min_wkly=3, max_wkly=3, target_2wk=6, target_w1=3, target_w2=3, preferred_vehicles=["731"], available_weekdays=[1, 2, 3], require_consecutive_days=True, min_weekend_days_off=2, previous_cycle_shifts=6, last_30_days_shifts=12, custom_notes="Mon-Wed consecutive block only"),
        DriverProfile("Kendall", "Afternoon", "Active", avail_days_per_wk=5, min_wkly=3, max_wkly=5, target_2wk=7, target_w1=4, target_w2=3, preferred_vehicles=["745", "753", "766"], available_weekdays=[0, 1, 2, 4, 5], min_weekend_days_off=1, previous_cycle_shifts=7, last_30_days_shifts=16),
    ]


def generate_synthetic_fleet(
    num_vehicles: int = 7,
    active_count: int = 5,
    start_vehicle_id: int = 730,
) -> List[VehicleSpec]:
    """
    Procedural factory that scaffolds a synthetic fleet of `num_vehicles` vehicles
    without requiring manual vehicle configuration.
    """
    fleet: List[VehicleSpec] = []
    for idx in range(num_vehicles):
        v_id = str(start_vehicle_id + idx)
        status = "Active" if idx < active_count else "Grounded"
        fleet.append(VehicleSpec(vehicle_id=v_id, status=status, shifts_per_day=2))
    return fleet


def generate_synthetic_drivers(
    num_drivers: int = 18,
    fleet: List[VehicleSpec] = None,
    seed: int = 42,
) -> List[DriverProfile]:
    """
    Procedural factory that generates a balanced synthetic roster of Morning and Afternoon
    drivers with realistic availability windows, preferred vehicles, and shift targets.
    """
    import random

    rng = random.Random(seed)
    active_vids = [v.vehicle_id for v in (fleet or get_default_fleet()) if v.status == "Active"] or ACTIVE_VEHICLES
    default_pool = [d.name for d in get_default_drivers()]
    roster: List[DriverProfile] = []

    for i in range(num_drivers):
        name = default_pool[i] if i < len(default_pool) else f"Driver {i + 1:02d}"
        shift_type = "Morning" if i < (num_drivers // 2) else "Afternoon"
        avail_count = rng.choice([5, 6, 7])
        weekdays = sorted(rng.sample(range(7), k=avail_count))
        t_w1 = 4
        t_w2 = 4 if avail_count >= 6 else 3
        prefs = rng.sample(active_vids, k=min(2, len(active_vids)))
        roster.append(
            DriverProfile(
                name=name,
                shift_type=shift_type,
                status="Active",
                avail_days_per_wk=avail_count,
                min_wkly=3,
                max_wkly=min(5, avail_count),
                target_2wk=t_w1 + t_w2,
                target_w1=t_w1,
                target_w2=t_w2,
                preferred_vehicles=prefs,
                available_weekdays=weekdays,
                previous_cycle_shifts=t_w1 + t_w2,
                last_30_days_shifts=(t_w1 + t_w2) * 2,
            )
        )
    return roster


CONTROL_PANEL_REFERENCE_MATRIX: Dict[int, Dict[str, List[str]]] = {
    0: {"Morning": ["Morgan", "Jamie", "Jordan", "Riley", "Chris"], "Afternoon": ["Dakota", "Avery", "Kendall", "Quinn", "Harper"]},
    1: {"Morning": ["Riley", "Jamie", "Chris", "Casey", "Alex"], "Afternoon": ["Peyton", "Avery", "Dana", "Kendall", "Harper"]},
    2: {"Morning": ["Jordan", "Sam", "Taylor", "Casey", "Chris"], "Afternoon": ["Peyton", "Dakota", "Dana", "Logan", "Harper"]},
    3: {"Morning": ["Morgan", "Jamie", "Taylor", "Casey", "Alex"], "Afternoon": ["Peyton", "Dakota", "Dana", "Logan", "Reese"]},
    4: {"Morning": ["Morgan", "Jordan", "Sam", "Casey", "Chris"], "Afternoon": ["Dana", "Kendall", "Logan", "Quinn", "Reese"]},
    5: {"Morning": ["Morgan", "Jamie", "Taylor", "Riley", "Alex"], "Afternoon": ["Dakota", "Avery", "Kendall", "Logan", "Harper"]},
    6: {"Morning": ["Riley", "Jordan", "Sam", "Casey", "Alex"], "Afternoon": ["Dakota", "Avery", "Dana", "Quinn", "Reese"]},
    7: {"Morning": ["Morgan", "Jamie", "Jordan", "Casey", "Chris"], "Afternoon": ["Dakota", "Avery", "Kendall", "Quinn", "Harper"]},
    8: {"Morning": ["Morgan", "Jordan", "Riley", "Casey", "Chris"], "Afternoon": ["Peyton", "Avery", "Kendall", "Logan", "Harper"]},
    9: {"Morning": ["Morgan", "Jordan", "Sam", "Taylor", "Alex"], "Afternoon": ["Peyton", "Dakota", "Dana", "Logan", "Harper"]},
    10: {"Morning": ["Riley", "Jamie", "Sam", "Chris", "Alex"], "Afternoon": ["Peyton", "Avery", "Logan", "Quinn", "Reese"]},
    11: {"Morning": ["Morgan", "Taylor", "Sam", "Casey", "Chris"], "Afternoon": ["Dana", "Harper", "Kendall", "Logan", "Reese"]},
    12: {"Morning": ["Riley", "Jamie", "Taylor", "Casey", "Alex"], "Afternoon": ["Dakota", "Harper", "Dana", "Quinn", "Reese"]},
    13: {"Morning": ["Riley", "Jamie", "Sam", "Taylor", "Alex"], "Afternoon": ["Dakota", "Avery", "Dana", "Quinn", "Reese"]},
}


def build_control_panel_baseline_result(
    fleet: List[VehicleSpec] = None,
    drivers: List[DriverProfile] = None,
    system_params: SystemConstraintParams = None,
    cycle_dates: CycleDateConfig = None,
    config: SolverConfig = None,
) -> ScheduleResult:
    """Constructs a ScheduleResult from the reference matrix, respecting live fleet Active/Grounded status and cycle_dates."""
    if fleet is None:
        fleet = get_default_fleet()
    if drivers is None:
        drivers = get_default_drivers()
    if system_params is None:
        system_params = SystemConstraintParams()
    if cycle_dates is None:
        cycle_dates = CycleDateConfig()
    if config is None:
        config = SolverConfig()

    dynamic_labels = cycle_dates.day_labels
    assignments: List[AssignmentRecord] = []
    grid_lookup: Dict[Tuple[int, str, str], str] = {}
    driver_lookup: Dict[Tuple[str, int], Tuple[str, str]] = {
        (d.name, day_idx): ("OFF", "—")
        for d in drivers
        for day_idx in range(cycle_dates.cycle_length_days)
    }

    for day_idx, week_num, day_label, iso_date in dynamic_labels:
        day_data = CONTROL_PANEL_REFERENCE_MATRIX.get(day_idx % 14, CONTROL_PANEL_REFERENCE_MATRIX[0])
        for shift in SHIFTS:
            for v_spec in fleet:
                v_id = v_spec.vehicle_id
                is_active_today = v_spec.is_active_on_day(day_idx)
                if is_active_today and v_id in ACTIVE_VEHICLES:
                    v_idx = ACTIVE_VEHICLES.index(v_id)
                    driver_name = day_data[shift][v_idx]
                    rec = AssignmentRecord(
                        day_idx=day_idx,
                        week_num=week_num,
                        day_label=day_label,
                        calendar_date=iso_date,
                        vehicle=v_id,
                        shift=shift,
                        driver=driver_name,
                    )
                    assignments.append(rec)
                    grid_lookup[(day_idx, v_id, shift)] = driver_name
                    driver_lookup[(driver_name, day_idx)] = (shift, v_id)
                elif is_active_today:
                    grid_lookup[(day_idx, v_id, shift)] = "UNASSIGNED (Click Solve)"
                else:
                    grid_lookup[(day_idx, v_id, shift)] = "GROUNDED"

    return ScheduleResult(
        status="OPTIMAL (Control Panel Baseline)",
        objective_value=0.0,
        solve_time_seconds=0.01,
        fleet=fleet,
        system_params=system_params,
        cycle_dates=cycle_dates,
        driver_profiles=drivers,
        assignments=assignments,
        grid_lookup=grid_lookup,
        driver_lookup=driver_lookup,
        config=config,
    )
