"""Google OR-Tools CP-SAT Solver backed by SQLAlchemy 2.0 PostgreSQL ORM Models."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
import streamlit as st

from ortools.sat.python import cp_model
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.database import (
    EMAIL_SETTINGS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    AsyncSessionLocal,
    CycleDateConfigORM,
    DriverProfileORM,
    SolverConfigORM,
    SystemConstraintParamsORM,
    VehicleSpecORM,
)
from src.default_data import (
    ACTIVE_VEHICLES,
    CONTROL_PANEL_REFERENCE_MATRIX,
    SHIFTS,
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.mid_cycle_freeze import (
    compute_crew_aware_scaled_targets,
    extract_locked_cycle_state,
)
from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    SEAT_1_SUFFIX,
    SEAT_2_SUFFIX,
    SHIFT_TIME_WINDOWS,
    AssignmentRecord,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _get_driver_two_person_qualified_map,
    _get_vehicle_crew_size,
    _get_vehicle_crew_size_map,
    _is_driver_two_person_qualified,
    _normalize_crew_size,
    _set_driver_qualified_attr,
    _set_vehicle_crew_size_attr,
    _shift_key_for_seat,
    generate_day_labels,
    normalize_raw_shift,
)
from src.serialization import _rebuild_assignments_and_lookups_from_grid

OPEN_SHIFT_LABEL = "OPEN (Unfilled)"


def _coerce_vehicle_orm(v: Union[VehicleSpecORM, VehicleSpec], idx: int = 0) -> VehicleSpecORM:
    if isinstance(v, VehicleSpecORM):
        return v
    return VehicleSpecORM.from_domain(v, display_order=idx)


def _coerce_vehicle_domain(v: Union[VehicleSpecORM, VehicleSpec]) -> VehicleSpec:
    if isinstance(v, VehicleSpec):
        return v
    dom = v.to_domain()
    if hasattr(v, "_crew_size_override"):
        _set_vehicle_crew_size_attr(dom, getattr(v, "_crew_size_override"))
    return dom


def _coerce_driver_orm(
    d: Union[DriverProfileORM, DriverProfile],
    idx: int = 0,
    valid_vehicle_ids: Optional[set[str]] = None,
) -> DriverProfileORM:
    if isinstance(d, DriverProfileORM):
        return d
    return DriverProfileORM.from_domain(d, roster_order=idx, valid_vehicle_ids=valid_vehicle_ids)


def _coerce_driver_domain(d: Union[DriverProfileORM, DriverProfile]) -> DriverProfile:
    if isinstance(d, DriverProfile):
        return d
    dom = d.to_domain()
    if hasattr(d, "_two_person_qualified_override"):
        _set_driver_qualified_attr(dom, getattr(d, "_two_person_qualified_override"))
    return dom


def _coerce_system_params_orm(
    sp: Optional[Union[SystemConstraintParamsORM, SystemConstraintParams]]
) -> SystemConstraintParamsORM:
    if sp is None:
        return SystemConstraintParamsORM.from_domain(SystemConstraintParams())
    if isinstance(sp, SystemConstraintParamsORM):
        return sp
    return SystemConstraintParamsORM.from_domain(sp)


def _coerce_system_params_domain(
    sp: Optional[Union[SystemConstraintParamsORM, SystemConstraintParams]]
) -> SystemConstraintParams:
    if sp is None:
        return SystemConstraintParams()
    if isinstance(sp, SystemConstraintParams):
        return sp
    return sp.to_domain()


def _coerce_cycle_dates_orm(
    cd: Optional[Union[CycleDateConfigORM, CycleDateConfig]]
) -> CycleDateConfigORM:
    if cd is None:
        return CycleDateConfigORM.from_domain(CycleDateConfig())
    if isinstance(cd, CycleDateConfigORM):
        return cd
    return CycleDateConfigORM.from_domain(cd)


def _coerce_cycle_dates_domain(
    cd: Optional[Union[CycleDateConfigORM, CycleDateConfig]]
) -> CycleDateConfig:
    if cd is None:
        return CycleDateConfig()
    if isinstance(cd, CycleDateConfig):
        return cd
    return cd.to_domain()


def _coerce_solver_config_orm(
    cfg: Optional[Union[SolverConfigORM, SolverConfig]]
) -> SolverConfigORM:
    if cfg is None:
        return SolverConfigORM.from_domain(SolverConfig())
    if isinstance(cfg, SolverConfigORM):
        return cfg
    return SolverConfigORM.from_domain(cfg)


def _coerce_solver_config_domain(
    cfg: Optional[Union[SolverConfigORM, SolverConfig]]
) -> SolverConfig:
    if cfg is None:
        return SolverConfig()
    if isinstance(cfg, SolverConfig):
        return cfg
    return cfg.to_domain()


class FleetScheduleSolver:
    """
    Formulates and solves the 14-day, 7-vehicle, 18-driver scheduling problem via CP-SAT,
    supporting both solo (`Crew Size = 1`) and 2-person crew (`Crew Size = 2`) vehicles,
    mid-cycle freeze locking, crew-aware target scaling, consecutive-day / weekend rest
    guardrails, and optional reference schedule anchoring.
    """

    def __init__(
        self,
        fleet: Optional[Sequence[Union[VehicleSpecORM, VehicleSpec]]] = None,
        drivers: Optional[Sequence[Union[DriverProfileORM, DriverProfile]]] = None,
        system_params: Optional[Union[SystemConstraintParamsORM, SystemConstraintParams]] = None,
        cycle_dates: Optional[Union[CycleDateConfigORM, CycleDateConfig]] = None,
        config: Optional[Union[SolverConfigORM, SolverConfig]] = None,
        previous_result: Optional[ScheduleResult] = None,
        previous_assignments: Optional[Sequence[AssignmentRecordORM]] = None,
        previous_metadata: Optional[ActiveScheduleMetadataORM] = None,
        preceding_published_block: Optional[ScheduleResult] = None,
    ):
        raw_fleet = (
            list(fleet)
            if fleet is not None
            else list(st.session_state.get("fleet", get_default_fleet()))
        )
        raw_drivers = (
            list(drivers)
            if drivers is not None
            else list(st.session_state.get("drivers", get_default_drivers()))
        )
        raw_sys_params = (
            system_params
            if system_params is not None
            else st.session_state.get("system_params", SystemConstraintParams())
        )
        raw_cycle_dates = (
            cycle_dates
            if cycle_dates is not None
            else st.session_state.get("cycle_dates", CycleDateConfig())
        )
        raw_config = (
            config
            if config is not None
            else st.session_state.get("config", SolverConfig())
        )

        # Store domain models
        self.fleet: List[VehicleSpec] = [_coerce_vehicle_domain(v) for v in raw_fleet]
        self.drivers: List[DriverProfile] = [_coerce_driver_domain(d) for d in raw_drivers]
        self.system_params: SystemConstraintParams = _coerce_system_params_domain(raw_sys_params)
        self.cycle_dates: CycleDateConfig = _coerce_cycle_dates_domain(raw_cycle_dates)
        self.config: SolverConfig = _coerce_solver_config_domain(raw_config)
        self.preceding_published_block: Optional[ScheduleResult] = preceding_published_block

        # Store authoritative SQLAlchemy ORM instances
        self.fleet_orm: List[VehicleSpecORM] = [
            _coerce_vehicle_orm(v, idx) for idx, v in enumerate(raw_fleet)
        ]
        valid_vids = {v.vehicle_id for v in self.fleet_orm}
        self.all_drivers_orm: List[DriverProfileORM] = [
            _coerce_driver_orm(d, idx, valid_vids) for idx, d in enumerate(raw_drivers)
        ]
        self.drivers_orm: List[DriverProfileORM] = [
            d for d in self.all_drivers_orm if d.status.strip().lower() == "active"
        ]
        self.system_params_orm: SystemConstraintParamsORM = _coerce_system_params_orm(raw_sys_params)
        self.cycle_dates_orm: CycleDateConfigORM = _coerce_cycle_dates_orm(raw_cycle_dates)
        self.config_orm: SolverConfigORM = _coerce_solver_config_orm(raw_config)

        # Build previous schedule lookup state from database ORM records or previous_result
        self.previous_result = previous_result
        self.previous_grid_lookup: Dict[Tuple[int, str, str], str] = {}
        self.previous_driver_lookup: Dict[Tuple[str, int], Tuple[str, str]] = {}
        self.has_previous_state: bool = False

        if previous_metadata is not None or previous_assignments is not None:
            self.has_previous_state = True
            horizon = int(self.cycle_dates_orm.cycle_length_days)
            for d_orm in self.all_drivers_orm:
                for t in range(horizon):
                    self.previous_driver_lookup[(d_orm.name, t)] = ("OFF", "—")

            if previous_metadata is not None and previous_metadata.grid_lookup_serialized:
                for k_str, val in previous_metadata.grid_lookup_serialized.items():
                    parts = k_str.split("|")
                    if len(parts) == 3 and parts[0].strip().lstrip("-").isdigit():
                        self.previous_grid_lookup[(int(parts[0]), parts[1], parts[2])] = str(val)

            if previous_metadata is not None and previous_metadata.driver_lookup_serialized:
                for k_str, val_list in previous_metadata.driver_lookup_serialized.items():
                    parts = k_str.split("|")
                    if len(parts) == 2 and parts[1].strip().lstrip("-").isdigit() and len(val_list) >= 2:
                        self.previous_driver_lookup[(parts[0], int(parts[1]))] = (
                            str(val_list[0]),
                            str(val_list[1]),
                        )

            if previous_assignments is not None:
                for a_orm in previous_assignments:
                    t_idx = int(a_orm.day_idx)
                    self.previous_grid_lookup[(t_idx, a_orm.vehicle, a_orm.shift)] = a_orm.driver
                    self.previous_driver_lookup[(a_orm.driver, t_idx)] = (a_orm.shift, a_orm.vehicle)

            if self.previous_result is None and self.previous_grid_lookup:
                prev_assigns, prev_clean_grid, prev_drv_lookup = (
                    _rebuild_assignments_and_lookups_from_grid(
                        self.previous_grid_lookup,
                        self.fleet,
                        self.drivers,
                        self.cycle_dates,
                    )
                )
                self.previous_result = ScheduleResult(
                    status=(
                        str(previous_metadata.status)
                        if previous_metadata is not None
                        else "OPTIMAL"
                    ),
                    objective_value=(
                        float(previous_metadata.objective_value)
                        if previous_metadata is not None
                        else 0.0
                    ),
                    solve_time_seconds=(
                        float(previous_metadata.solve_time_seconds)
                        if previous_metadata is not None
                        else 0.0
                    ),
                    fleet=list(self.fleet),
                    system_params=self.system_params,
                    cycle_dates=self.cycle_dates,
                    driver_profiles=list(self.drivers),
                    assignments=prev_assigns,
                    grid_lookup=prev_clean_grid,
                    driver_lookup=prev_drv_lookup,
                    config=self.config,
                )

        elif previous_result is not None:
            self.has_previous_state = True
            self.previous_grid_lookup = dict(previous_result.grid_lookup)
            self.previous_driver_lookup = dict(previous_result.driver_lookup)

        self.model = cp_model.CpModel()
        self.x: Dict[Any, cp_model.IntVar] = {}
        self.unfilled: Dict[Any, cp_model.IntVar] = {}

    @classmethod
    async def from_db_session(
        cls,
        session: AsyncSession,
        previous_result: Optional[ScheduleResult] = None,
    ) -> "FleetScheduleSolver":
        """
        Loads all SQLAlchemy ORM models (`VehicleSpecORM`, `DriverProfileORM`,
        `SystemConstraintParamsORM`, `CycleDateConfigORM`, `SolverConfigORM`,
        `AssignmentRecordORM`, and `ActiveScheduleMetadataORM`) directly from
        PostgreSQL, hydrates `crew_size` and `two_person_qualified` from metadata row `id=5`,
        and constructs a `FleetScheduleSolver`.
        """
        v_stmt = (
            select(VehicleSpecORM)
            .options(selectinload(VehicleSpecORM.grounding_record))
            .order_by(VehicleSpecORM.display_order, VehicleSpecORM.vehicle_id)
        )
        fleet_orms = (await session.execute(v_stmt)).scalars().all()

        d_stmt = (
            select(DriverProfileORM)
            .options(
                selectinload(DriverProfileORM.available_weekday_rows),
                selectinload(DriverProfileORM.unavailable_day_rows),
                selectinload(DriverProfileORM.preferred_vehicle_rows),
            )
            .order_by(DriverProfileORM.roster_order, DriverProfileORM.name)
        )
        driver_orms = (await session.execute(d_stmt)).scalars().all()

        sp_orm = await session.get(SystemConstraintParamsORM, 1)
        cd_orm = await session.get(CycleDateConfigORM, 1)
        cfg_orm = await session.get(SolverConfigORM, 1)
        meta_orm = await session.get(ActiveScheduleMetadataORM, 1)

        a_stmt = select(AssignmentRecordORM).order_by(
            AssignmentRecordORM.day_idx,
            AssignmentRecordORM.vehicle,
            AssignmentRecordORM.shift,
        )
        assign_orms = (await session.execute(a_stmt)).scalars().all()

        solver_inst = cls(
            fleet=fleet_orms if fleet_orms else None,
            drivers=driver_orms if driver_orms else None,
            system_params=sp_orm,
            cycle_dates=cd_orm,
            config=cfg_orm,
            previous_result=previous_result,
            previous_assignments=assign_orms if assign_orms else None,
            previous_metadata=meta_orm,
        )

        from src.state_persistence import _load_json_meta_row

        meta5 = await _load_json_meta_row(session, EMAIL_SETTINGS_META_ID)
        c_map = (
            dict(meta5.get("vehicle_crew_sizes", {}))
            if isinstance(meta5, dict) and isinstance(meta5.get("vehicle_crew_sizes"), dict)
            else _get_vehicle_crew_size_map()
        )
        q_map = (
            dict(meta5.get("driver_two_person_qualified", {}))
            if isinstance(meta5, dict) and isinstance(meta5.get("driver_two_person_qualified"), dict)
            else _get_driver_two_person_qualified_map()
        )
        for v_spec in solver_inst.fleet:
            _set_vehicle_crew_size_attr(
                v_spec, _normalize_crew_size(c_map.get(v_spec.vehicle_id, 1))
            )
        for d_prof in solver_inst.drivers:
            _set_driver_qualified_attr(d_prof, bool(q_map.get(d_prof.name, False)))
        return solver_inst

    @staticmethod
    def _orm_available_weekdays(d_orm: DriverProfileORM) -> List[int]:
        """Extracts sorted available weekday indices (0..6) from the ORM junction collection."""
        return sorted(int(r.weekday_idx) for r in d_orm.available_weekday_rows)

    @staticmethod
    def _orm_unavailable_days(d_orm: DriverProfileORM) -> List[int]:
        """Extracts sorted unavailable cycle day indices (0..13) from the ORM junction collection."""
        return sorted(int(r.day_idx) for r in d_orm.unavailable_day_rows)

    @staticmethod
    def _orm_preferred_vehicles(d_orm: DriverProfileORM) -> List[str]:
        """Extracts preferred vehicle IDs ordered by `preference_rank` from the ORM junction collection."""
        return [
            r.vehicle_id
            for r in sorted(d_orm.preferred_vehicle_rows, key=lambda x: int(x.preference_rank))
        ]

    def _is_vehicle_active_on_day(
        self,
        v_orm: VehicleSpecORM,
        day_idx: int,
        freeze_cutoff: int,
    ) -> bool:
        """
        Determines if a `VehicleSpecORM` is active on `day_idx` using database state.
        """
        if day_idx < freeze_cutoff and self.has_previous_state:
            for s in SHIFTS:
                prev_drv = self.previous_grid_lookup.get((day_idx, v_orm.vehicle_id, s), "GROUNDED")
                if prev_drv not in (
                    "GROUNDED",
                    "UNASSIGNED",
                    "UNASSIGNED (Click Solve)",
                    OPEN_SHIFT_LABEL,
                    "—",
                ):
                    return True
            return False

        is_status_active = v_orm.status.strip().lower() == "active"
        if is_status_active:
            return True

        grounded_from = (
            int(v_orm.grounding_record.grounded_from_day_idx)
            if v_orm.grounding_record is not None
            else None
        )
        if grounded_from is not None and day_idx < grounded_from:
            return True
        return False

    def _compute_scaled_targets(
        self,
        active_day_matrix: Dict[Tuple[str, int], bool],
        freeze_cutoff: int,
    ) -> Dict[str, Tuple[int, int, int]]:
        """
        Computes `(effective_target_2wk, effective_target_w1, effective_target_w2)` for each active
        `DriverProfileORM`.
        """
        horizon = int(self.cycle_dates_orm.cycle_length_days)
        scaled: Dict[str, Tuple[int, int, int]] = {}

        locked_worked: Dict[str, int] = {d.name: 0 for d in self.drivers_orm}
        locked_w1: Dict[str, int] = {d.name: 0 for d in self.drivers_orm}
        locked_w2: Dict[str, int] = {d.name: 0 for d in self.drivers_orm}
        if freeze_cutoff > 0 and self.has_previous_state:
            for d in self.drivers_orm:
                for t in range(min(freeze_cutoff, horizon)):
                    shf, veh = self.previous_driver_lookup.get((d.name, t), ("OFF", "—"))
                    if shf != "OFF" and veh not in ("—", "GROUNDED"):
                        locked_worked[d.name] += 1
                        if t < 7:
                            locked_w1[d.name] += 1
                        else:
                            locked_w2[d.name] += 1

        for s in SHIFTS:
            shift_drivers = [d for d in self.drivers_orm if d.shift_type == s]
            if not shift_drivers:
                continue

            w1_supply = sum(
                1
                for v in self.fleet_orm
                for t in range(min(7, horizon))
                if active_day_matrix[(v.vehicle_id, t)]
            )
            w2_supply = sum(
                1
                for v in self.fleet_orm
                for t in range(7, horizon)
                if active_day_matrix[(v.vehicle_id, t)]
            )
            total_supply = w1_supply + w2_supply

            eff_2wk = {d.name: max(locked_worked[d.name], int(d.target_2wk)) for d in shift_drivers}
            eff_w1 = {d.name: max(locked_w1[d.name], int(d.target_w1)) for d in shift_drivers}
            eff_w2 = {d.name: max(locked_w2[d.name], int(d.target_w2)) for d in shift_drivers}

            reductions_taken = {d.name: 0 for d in shift_drivers}

            while sum(eff_2wk.values()) > total_supply:
                candidates = [
                    d
                    for d in shift_drivers
                    if eff_2wk[d.name] > locked_worked[d.name] and eff_2wk[d.name] > 1
                ]
                if not candidates:
                    break

                candidates.sort(
                    key=lambda d: (
                        reductions_taken[d.name] * 3
                        - int(d.last_30_days_shifts)
                        + (4 if bool(d.priority_boost) else 0)
                        - eff_2wk[d.name]
                    )
                )
                chosen = candidates[0]
                eff_2wk[chosen.name] -= 1
                reductions_taken[chosen.name] += 1

                if eff_w2[chosen.name] > locked_w2[chosen.name] and (
                    eff_w2[chosen.name] >= eff_w1[chosen.name] or freeze_cutoff >= 7
                ):
                    eff_w2[chosen.name] -= 1
                elif eff_w1[chosen.name] > locked_w1[chosen.name]:
                    eff_w1[chosen.name] -= 1

            for d in shift_drivers:
                scaled[d.name] = (eff_2wk[d.name], eff_w1[d.name], eff_w2[d.name])

        return scaled

    def solve(self, anchor_to_reference: bool = False) -> ScheduleResult:
        """
        OR-Tools CP-SAT Solver supporting selective 2-person vehicle crews (`Crew Size = 1 vs 2`),
        mid-cycle freeze lock enforcement (`d < freeze_before_day_idx`), cumulative 2-week & weekly
        shift accounting (`locked_shifts + active_decision_vars`), crew-aware dynamic target scaling
        under mid-cycle vehicle groundings, consecutive-day / weekend rest guardrails across
        the freeze boundary, and optional reference schedule anchoring (`anchor_to_reference`).
        """
        t0 = time.perf_counter()
        raw_fleet = (
            getattr(self, "fleet", None)
            or getattr(self, "_fleet", None)
            or getattr(self, "vehicles", None)
            or st.session_state.get("fleet", get_default_fleet())
        )
        raw_drivers = (
            getattr(self, "drivers", None)
            or getattr(self, "_drivers", None)
            or getattr(self, "driver_profiles", None)
            or st.session_state.get("drivers", get_default_drivers())
        )
        fleet: List[VehicleSpec] = [_coerce_vehicle_domain(v) for v in raw_fleet]
        drivers: List[DriverProfile] = [_coerce_driver_domain(d) for d in raw_drivers]
        sys_params: SystemConstraintParams = _coerce_system_params_domain(
            getattr(self, "system_params", None)
            or getattr(self, "_system_params", None)
            or st.session_state.get("system_params", SystemConstraintParams())
        )
        cycle_dates: CycleDateConfig = _coerce_cycle_dates_domain(
            getattr(self, "cycle_dates", None)
            or getattr(self, "_cycle_dates", None)
            or st.session_state.get("cycle_dates", CycleDateConfig())
        )
        config: SolverConfig = _coerce_solver_config_domain(
            getattr(self, "config", None)
            or getattr(self, "_config", None)
            or st.session_state.get("config", SolverConfig())
        )
        prev_result: Optional[ScheduleResult] = (
            getattr(self, "previous_result", None)
            or getattr(self, "_previous_result", None)
        )

        num_days = int(cycle_dates.cycle_length_days)
        day_labels = cycle_dates.day_labels
        requested_freeze = max(0, min(int(config.freeze_before_day_idx), num_days))

        # Fallback to active published schedule if freeze_before_day_idx > 0 and prev_result was omitted
        if requested_freeze > 0 and prev_result is None:
            primary_sched = st.session_state.get("schedule_result")
            if isinstance(primary_sched, ScheduleResult):
                prev_result = primary_sched

        preceding_block: Optional[ScheduleResult] = getattr(self, "preceding_published_block", None)
        locked_state = extract_locked_cycle_state(
            lock_source=prev_result,
            fleet=fleet,
            drivers=drivers,
            num_days=num_days,
            freeze_before_day_idx=requested_freeze,
            preceding_block=preceding_block,
        )
        freeze_cutoff = locked_state.freeze_cutoff
        shifts_tuple = ("Morning", "Afternoon")

        # Resolve crew sizes and driver 2-person qualifications
        veh_crew_sizes: Dict[str, int] = {
            v.vehicle_id: _get_vehicle_crew_size(v, result=prev_result) for v in fleet
        }
        drv_qualified: Dict[str, bool] = {
            d.name: _is_driver_two_person_qualified(d, result=prev_result) for d in drivers
        }
        for v in fleet:
            _set_vehicle_crew_size_attr(v, veh_crew_sizes[v.vehicle_id])
        for d in drivers:
            _set_driver_qualified_attr(d, drv_qualified[d.name])

        # Determine required seats per (vehicle, day) — preserving Seat 2 on locked days if worked in prev_result
        seats_by_veh_day: Dict[Tuple[int, int], Tuple[int, ...]] = {}
        for v_idx, v_spec in enumerate(fleet):
            v_id = v_spec.vehicle_id
            c_size = veh_crew_sizes.get(v_id, 1)
            for t in range(num_days):
                if t < freeze_cutoff:
                    had_seat2 = any(
                        (t, v_id, _shift_key_for_seat(s, 2)) in locked_state.locked_slot_occupants
                        for s in shifts_tuple
                    )
                    seats_by_veh_day[(v_idx, t)] = (1, 2) if (c_size == 2 or had_seat2) else (1,)
                else:
                    seats_by_veh_day[(v_idx, t)] = (1, 2) if c_size == 2 else (1,)

        any_two_person_active = any(
            veh_crew_sizes.get(v.vehicle_id, 1) == 2
            and any(v.is_active_on_day(t) for t in range(freeze_cutoff, num_days))
            for v in fleet
        )

        scaled_targets = compute_crew_aware_scaled_targets(
            fleet=fleet,
            drivers=drivers,
            veh_crew_sizes=veh_crew_sizes,
            locked_state=locked_state,
            num_days=num_days,
        )

        model = cp_model.CpModel()
        self.model = model

        # Decision Variables: x[(d_idx, v_idx, t, s, seat)] in {0, 1}
        x: Dict[Tuple[int, int, int, str, int], cp_model.IntVar] = {}
        work: Dict[Tuple[int, int], cp_model.IntVar] = {}
        unfilled: Dict[Tuple[int, int, str, int], cp_model.IntVar] = {}
        self.x = x
        self.unfilled = unfilled

        for d_idx in range(len(drivers)):
            for t in range(num_days):
                work[(d_idx, t)] = model.NewBoolVar(f"work_d{d_idx}_t{t}")

        for v_idx, v_spec in enumerate(fleet):
            for t in range(num_days):
                seats_for_vt = seats_by_veh_day[(v_idx, t)]
                for s in shifts_tuple:
                    for seat in seats_for_vt:
                        for d_idx in range(len(drivers)):
                            x[(d_idx, v_idx, t, s, seat)] = model.NewBoolVar(
                                f"x_d{d_idx}_v{v_idx}_t{t}_{s}_seat{seat}"
                            )

        # 1. Hard Constraint — Single Shift Per Driver Per Day & Mid-Cycle Locked Work Clamping
        for d_idx, drv in enumerate(drivers):
            is_drv_active = drv.status.strip().lower() == "active"
            for t in range(num_days):
                day_vars = [
                    x[(d_idx, v_idx, t, s, seat)]
                    for v_idx in range(len(fleet))
                    for s in shifts_tuple
                    for seat in seats_by_veh_day[(v_idx, t)]
                ]
                if t < freeze_cutoff:
                    # Clamp directly to locked work state from published active schedule
                    locked_w = int(locked_state.locked_driver_work.get((drv.name, t), 0))
                    model.Add(work[(d_idx, t)] == locked_w)
                    model.Add(sum(day_vars) == locked_w)
                else:
                    model.Add(work[(d_idx, t)] == sum(day_vars))
                    if not is_drv_active:
                        model.Add(work[(d_idx, t)] == 0)

        # 2. Coverage, Mid-Cycle Slot Lock (t < freeze_cutoff), Availability & 2-Person Qualification Gate
        for t in range(num_days):
            is_locked_day = t < freeze_cutoff
            for v_idx, v_spec in enumerate(fleet):
                v_id = v_spec.vehicle_id
                c_size = veh_crew_sizes.get(v_id, 1)
                seats_for_vt = seats_by_veh_day[(v_idx, t)]

                for s in shifts_tuple:
                    for seat in seats_for_vt:
                        s_key = _shift_key_for_seat(s, seat)
                        slot_driver_vars = [x[(d_idx, v_idx, t, s, seat)] for d_idx in range(len(drivers))]

                        if is_locked_day:
                            locked_drv_name = locked_state.locked_slot_occupants.get((t, v_id, s_key))
                            matched_d_idx = next(
                                (
                                    idx
                                    for idx, d_obj in enumerate(drivers)
                                    if locked_drv_name is not None and d_obj.name == locked_drv_name
                                ),
                                None,
                            )
                            for d_idx in range(len(drivers)):
                                model.Add(
                                    x[(d_idx, v_idx, t, s, seat)]
                                    == (1 if d_idx == matched_d_idx else 0)
                                )
                            continue

                        # Unlocked day (t >= freeze_cutoff)
                        if not v_spec.is_active_on_day(t):
                            for d_idx in range(len(drivers)):
                                model.Add(x[(d_idx, v_idx, t, s, seat)] == 0)
                            continue

                        for d_idx, drv in enumerate(drivers):
                            disallow = False
                            if drv.status.strip().lower() != "active":
                                disallow = True
                            elif config.strict_shift_type and drv.shift_type != s:
                                disallow = True
                            elif (t % 7) not in drv.available_weekdays:
                                disallow = True
                            elif t in drv.unavailable_days:
                                disallow = True
                            elif c_size == 2 and not drv_qualified.get(drv.name, False):
                                disallow = True

                            if disallow:
                                model.Add(x[(d_idx, v_idx, t, s, seat)] == 0)

                        u_var = model.NewBoolVar(f"unfilled_v{v_idx}_t{t}_{s}_seat{seat}")
                        unfilled[(v_idx, t, s, seat)] = u_var
                        model.Add(sum(slot_driver_vars) + u_var == 1)

        # 3. Cumulative Shift Accounting, Consecutive-Day & Weekend Guardrails, and Equity Objectives
        obj_terms: List[Any] = []

        for u_var in unfilled.values():
            obj_terms.append(u_var * (-10_000_000))

        max_30d = max((int(d.last_30_days_shifts) for d in drivers), default=16)

        for d_idx, drv in enumerate(drivers):
            if drv.status.strip().lower() != "active":
                continue

            locked_w1 = int(locked_state.locked_w1_counts.get(drv.name, 0))
            locked_w2 = int(locked_state.locked_w2_counts.get(drv.name, 0))
            locked_2wk = int(locked_state.locked_2wk_counts.get(drv.name, 0))

            # Total Evaluated Shifts = sum(locked shifts for d < freeze_cutoff) + sum(decision vars for d >= freeze_cutoff)
            unlocked_w1_days = [t for t in range(min(7, freeze_cutoff), min(7, num_days))]
            unlocked_w2_days = [t for t in range(max(7, freeze_cutoff), min(14, num_days))]

            w1_sum = locked_w1 + sum(work[(d_idx, t)] for t in unlocked_w1_days)
            w2_sum = locked_w2 + sum(work[(d_idx, t)] for t in unlocked_w2_days)
            tot_sum = locked_2wk + sum(
                work[(d_idx, t)] for t in range(freeze_cutoff, num_days)
            )

            eff_target_2wk, eff_target_w1, eff_target_w2 = scaled_targets[drv.name]

            eff_max_w1 = max(int(drv.max_wkly), locked_w1, eff_target_w1)
            eff_max_w2 = max(int(drv.max_wkly), locked_w2, eff_target_w2)
            model.Add(w1_sum <= min(7, eff_max_w1))
            if num_days > 7:
                model.Add(w2_sum <= min(num_days - 7, eff_max_w2))

            # Softly enforce min_wkly (scaled by eff_target_w1 / eff_target_w2 when fleet is grounded)
            eff_min_w1 = min(int(drv.min_wkly), eff_target_w1)
            eff_min_w2 = min(int(drv.min_wkly), eff_target_w2)
            if eff_min_w1 > 0:
                short_w1 = model.NewIntVar(0, 7, f"short_w1_d{d_idx}")
                model.Add(short_w1 >= eff_min_w1 - w1_sum)
                obj_terms.append(short_w1 * (-35_000))
            if num_days > 7 and eff_min_w2 > 0:
                short_w2 = model.NewIntVar(0, 7, f"short_w2_d{d_idx}")
                model.Add(short_w2 >= eff_min_w2 - w2_sum)
                obj_terms.append(short_w2 * (-35_000))

            # Weekend Rest Guardrail across Freeze Boundary (Sun=0, Sat=6 in W1; Sun=7, Sat=13 in W2)
            wknd_off_req = max(0, min(2, int(drv.min_weekend_days_off)))
            if wknd_off_req > 0:
                max_wknd_work = 2 - wknd_off_req
                if num_days >= 7 and freeze_cutoff <= 6:
                    w1_wknd_slk = model.NewIntVar(0, 2, f"wknd_slk_w1_d{d_idx}")
                    model.Add(work[(d_idx, 0)] + work[(d_idx, 6)] - max_wknd_work <= w1_wknd_slk)
                    obj_terms.append(w1_wknd_slk * (-250_000))
                if num_days >= 14 and freeze_cutoff <= 13:
                    w2_wknd_slk = model.NewIntVar(0, 2, f"wknd_slk_w2_d{d_idx}")
                    model.Add(work[(d_idx, 7)] + work[(d_idx, 13)] - max_wknd_work <= w2_wknd_slk)
                    obj_terms.append(w2_wknd_slk * (-250_000))

            # Hard Consecutive-Days Guardrail (<= MAX_CONSECUTIVE_DAYS_LIMIT = 6) across Freeze & Cycle Boundaries
            consec_cap = max(
                1,
                min(
                    MAX_CONSECUTIVE_DAYS_LIMIT,
                    int(drv.max_consecutive_days or MAX_CONSECUTIVE_DAYS_LIMIT),
                ),
            )
            window_len = MAX_CONSECUTIVE_DAYS_LIMIT + 1
            if num_days >= window_len:
                for start_t in range(num_days - window_len + 1):
                    end_t = start_t + window_len - 1
                    if end_t >= freeze_cutoff:
                        model.Add(
                            sum(work[(d_idx, start_t + k)] for k in range(window_len))
                            <= MAX_CONSECUTIVE_DAYS_LIMIT
                        )

            # Carry-over streak from immediately preceding cycle when freeze_cutoff == 0
            prior_streak = int(locked_state.prior_cycle_trailing_streak.get(drv.name, 0))
            if prior_streak > 0:
                rem_allowed = max(0, MAX_CONSECUTIVE_DAYS_LIMIT - prior_streak)
                span_in_cur = rem_allowed + 1
                if span_in_cur <= num_days and (span_in_cur - 1) >= freeze_cutoff:
                    model.Add(
                        sum(work[(d_idx, t)] for t in range(span_in_cur)) <= rem_allowed
                    )

            # Soft penalty for exceeding personal `drv.max_consecutive_days` (e.g. 5 days) on mutable windows
            if consec_cap < MAX_CONSECUTIVE_DAYS_LIMIT and num_days >= consec_cap + 1:
                for start_t in range(num_days - consec_cap):
                    end_t = start_t + consec_cap
                    if end_t >= freeze_cutoff:
                        excess_c = model.NewBoolVar(f"ex_consec_d{d_idx}_t{start_t}")
                        model.Add(
                            sum(work[(d_idx, start_t + k)] for k in range(consec_cap + 1))
                            <= consec_cap + excess_c
                        )
                        obj_terms.append(excess_c * (-4_500))

            # Cumulative 2-Week & Weekly Split Target Equity (Linear + Quadratic Variance Penalties)
            dev_2wk = model.NewIntVar(0, num_days, f"dev2wk_d{d_idx}")
            model.Add(dev_2wk >= tot_sum - eff_target_2wk)
            model.Add(dev_2wk >= eff_target_2wk - tot_sum)

            dev_2wk_sq = model.NewIntVar(0, num_days * num_days, f"dev2wk_sq_d{d_idx}")
            model.AddMultiplicationEquality(dev_2wk_sq, [dev_2wk, dev_2wk])

            dev_w1 = model.NewIntVar(0, 7, f"devw1_d{d_idx}")
            model.Add(dev_w1 >= w1_sum - eff_target_w1)
            model.Add(dev_w1 >= eff_target_w1 - w1_sum)
            dev_w1_sq = model.NewIntVar(0, 49, f"devw1_sq_d{d_idx}")
            model.AddMultiplicationEquality(dev_w1_sq, [dev_w1, dev_w1])

            dev_w2 = model.NewIntVar(0, 7, f"devw2_d{d_idx}")
            model.Add(dev_w2 >= w2_sum - eff_target_w2)
            model.Add(dev_w2 >= eff_target_w2 - w2_sum)
            dev_w2_sq = model.NewIntVar(0, 49, f"devw2_sq_d{d_idx}")
            model.AddMultiplicationEquality(dev_w2_sq, [dev_w2, dev_w2])

            boost_mult = 2 if drv.priority_boost else 1
            sharp_mult = 4 if config.enforce_exact_weekly_targets else 1

            w_2wk = max(4_500, int(config.weight_2wk_variance) * 4) * boost_mult * sharp_mult
            w_wk_split = (
                250_000
                if config.enforce_exact_weekly_targets
                else max(2_200, int(config.weight_weekly_split_variance) * 8) * boost_mult
            )

            obj_terms.append(dev_2wk * (-w_2wk))
            obj_terms.append(dev_2wk_sq * (-3_500 * sharp_mult))
            obj_terms.append((dev_w1 + dev_w2) * (-w_wk_split))
            obj_terms.append((dev_w1_sq + dev_w2_sq) * (-1_500))

            # Priority Boost ⭐ & 30-Day Rolling Equity Tie-Breakers
            if drv.priority_boost:
                obj_terms.append(tot_sum * min(600, int(config.weight_priority_boost_bonus)))
            equity_gap = max(0, max_30d - int(drv.last_30_days_shifts))
            if equity_gap > 0:
                obj_terms.append(
                    tot_sum * min(500, equity_gap * max(10, int(config.weight_30d_equity_bonus) // 6))
                )

            # Consecutive Working Days Preference
            consec_weight = (
                min(800, max(300, int(config.weight_consecutive_days) * 8))
                if drv.require_consecutive_days
                else min(150, int(config.weight_consecutive_days))
            )
            if consec_weight > 0:
                for t in range(max(0, freeze_cutoff - 1), num_days - 1):
                    both_work = model.NewBoolVar(f"adj_d{d_idx}_t{t}")
                    model.AddBoolAnd([work[(d_idx, t)], work[(d_idx, t + 1)]]).OnlyEnforceIf(both_work)
                    model.AddBoolOr([work[(d_idx, t)].Not(), work[(d_idx, t + 1)].Not()]).OnlyEnforceIf(
                        both_work.Not()
                    )
                    obj_terms.append(both_work * consec_weight)

            # Active Preferred Vehicle Ranking & 2-Person Qualified Capacity Preservation (Tie-Breaker Scaled)
            active_pref_list = [
                v_id
                for v_id in (drv.preferred_vehicles or [])
                if any(
                    v_obj.vehicle_id == v_id and v_obj.is_active_on_day(t)
                    for v_obj in fleet
                    for t in range(freeze_cutoff, num_days)
                )
            ]
            is_qual = drv_qualified.get(drv.name, False)

            for v_idx, v_spec in enumerate(fleet):
                v_id = v_spec.vehicle_id
                c_size = veh_crew_sizes.get(v_id, 1)

                pref_bonus = 0
                if v_id in active_pref_list:
                    rank_idx = active_pref_list.index(v_id)
                    pref_bonus = max(150, 750 // (rank_idx + 1))

                qual_capacity_bonus = 0
                if is_qual and any_two_person_active:
                    qual_capacity_bonus = 450 if c_size == 2 else -250

                slot_weight = pref_bonus + qual_capacity_bonus
                if slot_weight != 0:
                    for t in range(freeze_cutoff, num_days):
                        seats_for_vt = seats_by_veh_day[(v_idx, t)]
                        for s in shifts_tuple:
                            for seat in seats_for_vt:
                                obj_terms.append(x[(d_idx, v_idx, t, s, seat)] * slot_weight)

            # Minimal Perturbation on Unlocked Days (`t >= freeze_cutoff`) when `preserve_existing_schedule` is enabled
            if config.preserve_existing_schedule and prev_result is not None:
                w_day_keep = min(450, max(50, int(config.weight_day_work_change)))
                w_veh_keep = min(650, max(100, int(config.weight_unaffected_vehicle_change) // 2))
                for t in range(freeze_cutoff, num_days):
                    prev_shf, prev_veh = prev_result.driver_lookup.get((drv.name, t), ("OFF", "—"))
                    if prev_shf != "OFF" and prev_veh not in ("—", "GROUNDED"):
                        obj_terms.append(work[(d_idx, t)] * w_day_keep)
                        for v_idx, v_spec in enumerate(fleet):
                            if v_spec.vehicle_id == prev_veh and v_spec.is_active_on_day(t):
                                seats_for_vt = seats_by_veh_day[(v_idx, t)]
                                for s in shifts_tuple:
                                    if s == normalize_raw_shift(prev_shf):
                                        for seat in seats_for_vt:
                                            obj_terms.append(x[(d_idx, v_idx, t, s, seat)] * w_veh_keep)
                    else:
                        obj_terms.append((1 - work[(d_idx, t)]) * (w_day_keep // 2))

        # 4. Optional Reference Tie-Breaker (`anchor_to_reference`)
        weight_ref = int(config.weight_reference_similarity)
        if anchor_to_reference and weight_ref > 0:
            driver_idx_map = {drv.name: idx for idx, drv in enumerate(drivers)}
            veh_idx_map = {v_spec.vehicle_id: idx for idx, v_spec in enumerate(fleet)}
            for t, day_dict in CONTROL_PANEL_REFERENCE_MATRIX.items():
                if freeze_cutoff <= t < num_days:
                    for s in shifts_tuple:
                        ref_list = day_dict.get(s, [])
                        for ref_pos, ref_vid in enumerate(ACTIVE_VEHICLES):
                            if ref_pos >= len(ref_list):
                                continue
                            v_idx = veh_idx_map.get(ref_vid)
                            if v_idx is None or not fleet[v_idx].is_active_on_day(t):
                                continue
                            ref_driver = ref_list[ref_pos]
                            d_idx = driver_idx_map.get(ref_driver)
                            if d_idx is not None:
                                for seat in seats_by_veh_day[(v_idx, t)]:
                                    if (d_idx, v_idx, t, s, seat) in x:
                                        obj_terms.append(
                                            x[(d_idx, v_idx, t, s, seat)] * weight_ref
                                        )

        model.Maximize(sum(obj_terms))

        cp_solver = cp_model.CpSolver()
        cp_solver.parameters.max_time_in_seconds = max(1.0, float(config.time_limit_seconds))
        cp_solver.parameters.num_search_workers = max(1, int(config.num_search_workers))

        solve_status = cp_solver.Solve(model)
        elapsed = time.perf_counter() - t0

        if solve_status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            baseline = build_control_panel_baseline_result(
                fleet, drivers, sys_params, cycle_dates, config
            )
            baseline.status = "INFEASIBLE"
            baseline.solve_time_seconds = elapsed
            return baseline

        raw_grid: Dict[Tuple[int, str, str], str] = {}
        unfilled_count = 0
        for day_idx, _, _, _ in day_labels:
            is_locked_day = day_idx < freeze_cutoff
            for v_idx, v_spec in enumerate(fleet):
                v_id = v_spec.vehicle_id
                seats_for_vt = seats_by_veh_day[(v_idx, day_idx)]

                for s in shifts_tuple:
                    for seat in seats_for_vt:
                        s_key = _shift_key_for_seat(s, seat)
                        if is_locked_day:
                            locked_drv = locked_state.locked_slot_occupants.get((day_idx, v_id, s_key))
                            if locked_drv is not None:
                                raw_grid[(day_idx, v_id, s_key)] = locked_drv
                            elif prev_result is not None and (day_idx, v_id, s_key) in prev_result.grid_lookup:
                                raw_grid[(day_idx, v_id, s_key)] = prev_result.grid_lookup[(day_idx, v_id, s_key)]
                            else:
                                raw_grid[(day_idx, v_id, s_key)] = (
                                    OPEN_SHIFT_LABEL if v_spec.is_active_on_day(day_idx) else "GROUNDED"
                                )
                            continue

                        is_slot_explicitly_grounded = (
                            config.preserve_existing_schedule
                            and prev_result is not None
                            and str(prev_result.grid_lookup.get((day_idx, v_id, s_key), "")).strip().upper() == "GROUNDED"
                        )
                        if (not v_spec.is_active_on_day(day_idx) and not is_locked_day) or is_slot_explicitly_grounded:
                            raw_grid[(day_idx, v_id, s_key)] = "GROUNDED"
                            continue

                        assigned_drv: Optional[str] = None
                        for d_idx, drv in enumerate(drivers):
                            if cp_solver.Value(x[(d_idx, v_idx, day_idx, s, seat)]) == 1:
                                assigned_drv = drv.name
                                break

                        if assigned_drv is not None:
                            raw_grid[(day_idx, v_id, s_key)] = assigned_drv
                        else:
                            raw_grid[(day_idx, v_id, s_key)] = OPEN_SHIFT_LABEL
                            unfilled_count += 1

        assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
            raw_grid, fleet, drivers, cycle_dates
        )
        status_str = "OPTIMAL" if solve_status == cp_model.OPTIMAL else "FEASIBLE"
        if freeze_cutoff > 0:
            status_str = f"{status_str} (Locked Days 0–{freeze_cutoff - 1})"
        if unfilled_count > 0:
            status_str = f"{status_str} ({unfilled_count} Open Seat{'s' if unfilled_count != 1 else ''})"

        return ScheduleResult(
            status=status_str,
            objective_value=float(cp_solver.ObjectiveValue()),
            solve_time_seconds=float(elapsed),
            fleet=fleet,
            system_params=sys_params,
            cycle_dates=cycle_dates,
            driver_profiles=drivers,
            assignments=assignments,
            grid_lookup=clean_grid,
            driver_lookup=driver_lookup,
            config=config,
        )


def solve_schedule(
    drivers: Sequence[Union[DriverProfileORM, DriverProfile]] = None,
    fleet: Sequence[Union[VehicleSpecORM, VehicleSpec]] = None,
    system_params: Union[SystemConstraintParamsORM, SystemConstraintParams, None] = None,
    cycle_dates: Union[CycleDateConfigORM, CycleDateConfig, None] = None,
    config: Union[SolverConfigORM, SolverConfig, None] = None,
    previous_result: Optional[ScheduleResult] = None,
    anchor_to_reference: bool = False,
) -> ScheduleResult:
    """
    Pure, headless CP-SAT solver entrypoint decoupled from Streamlit UI state.
    Accepts domain dataclasses or SQLAlchemy ORM models and returns a `ScheduleResult`.
    """
    return FleetScheduleSolver(
        fleet=fleet if fleet is not None else get_default_fleet(),
        drivers=drivers if drivers is not None else get_default_drivers(),
        system_params=system_params,
        cycle_dates=cycle_dates,
        config=config,
        previous_result=previous_result,
    ).solve(anchor_to_reference=anchor_to_reference)

