"""Google OR-Tools CP-SAT Solver backed by SQLAlchemy 2.0 PostgreSQL ORM Models."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

import streamlit as st
from ortools.sat.python import cp_model
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.auth import AuthContext, require_manager
from src.database import (
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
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
    get_default_drivers,
    get_default_fleet,
)
from src.mid_cycle_freeze import (
    _build_ranking_snapshot_lookup,
    calendar_weekday_idx,
    compute_crew_aware_scaled_targets,
    extract_locked_cycle_state,
)
from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _get_driver_two_person_qualified_map,
    _get_vehicle_crew_size,
    _get_vehicle_crew_size_map,
    _is_called_out_cell,
    _is_driver_fill_in,
    _is_driver_two_person_qualified,
    _normalize_crew_size,
    _set_driver_fill_in_attr,
    _set_driver_qualified_attr,
    _set_vehicle_crew_size_attr,
    _shift_key_for_seat,
    get_solver_num_workers_limit,
    is_schedule_consistency_env_enabled,
    is_synthetic_slot_status,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
    normalize_raw_shift,
)
from src.ranking_engine import DriverRankingSnapshot
from src.schedule_consistency import (
    STATUS_RANKING_UNAVAILABLE,
    ConsistencyComparisonMetrics,
    ConsistencySolveDiagnostics,
    compute_consistency_comparison,
    compute_requirement_limited_shortfalls,
)
from src.serialization import _rebuild_assignments_and_lookups_from_grid
from src.solver_consistency import (
    _add_stage_3a_allocation_terms,
    _build_vehicle_free_core_model,
    _compute_driver_vehicle_slot_weights,
    _map_work_s_to_vehicles_deterministic,
    _solve_stage_3c1_vehicle_assignment,
    add_hard_driver_weekend_and_no_gaps_constraints,
    compute_consistency_baseline_budget,
    solve_hybrid_staged_consistency,
)

OPEN_SHIFT_LABEL = "OPEN (Unfilled)"
logger = logging.getLogger(__name__)
_ORIG_CP_SOLVER_SOLVE = cp_model.CpSolver.Solve


class _ZeroObjectiveStopCallback(cp_model.CpSolverSolutionCallback):
    """Halts non-negative Stage 1 minimization immediately upon hitting global lower bound 0."""

    def on_solution_callback(self) -> None:
        if round(self.ObjectiveValue()) <= 0:
            self.StopSearch()


def _solve_rank_priority_lexicographic(
    model: cp_model.CpModel,
    *,
    unfilled_vars: Sequence[cp_model.IntVar],
    wknd_slack_vars: Sequence[cp_model.IntVar],
    lower_terms: Sequence[Any],
    hint_vars: Sequence[cp_model.IntVar],
    total_time_budget: float,
    effective_workers: int,
    stage1_optimal_out: list[bool] | None = None,
    stage3_succeeded_out: list[bool] | None = None,
    stage3_hint_map: Mapping[cp_model.IntVar, int] | None = None,
    random_seed: int | None = None,
) -> tuple[int, cp_model.CpSolver]:
    """Enforces D-013a schedule-wide priority via staged lexicographic CP-SAT optimization.

    Priority 1: Minimize total unfilled vehicle seats (`sum(unfilled_vars)`).
    Priority 2: Subject to achieved coverage, minimize total missed weekend rest
        (`sum(wknd_slack_vars)`).
    Priority 3: Subject to hard upper bounds on both higher priorities, maximize
        lower-priority terms (Tier 2 soft cap, hard floor, soft min, targets, rank,
        consecutive days, preferred vehicles, and minimal perturbation).

    Because coverage and weekend rest are locked as hard constraints before Stage 3,
    no combination of lower-priority weights across the schedule can ever overturn
    either higher priority. Any non-optimal or timed-out stage sets `all_optimal=False`
    so the solver returns `FEASIBLE` (never falsely `OPTIMAL`) while preserving the
    best higher-priority incumbent.
    """
    t_start = time.perf_counter()

    def _remaining() -> float:
        return max(0.0, total_time_budget - (time.perf_counter() - t_start))

    def _apply_hints(src_solver: cp_model.CpSolver) -> None:
        model.clear_hints()
        for var in hint_vars:
            model.add_hint(var, src_solver.Value(var))

    best_solver: cp_model.CpSolver | None = None
    all_optimal = True
    stage3_ok = not bool(lower_terms)

    def _record_s3() -> None:
        if stage3_succeeded_out is not None:
            stage3_succeeded_out.clear()
            stage3_succeeded_out.append(stage3_ok)

    use_interleave = bool(stage3_hint_map) and effective_workers > 1
    locked_best_u: int | None = None
    locked_best_wknd: int | None = None

    def _new_seeded_solver(
        time_limit: float, *, interleave: bool | None = None
    ) -> cp_model.CpSolver:
        slv = cp_model.CpSolver()
        slv.parameters.max_time_in_seconds = time_limit
        slv.parameters.num_search_workers = effective_workers
        do_interleave = use_interleave if interleave is None else interleave
        if random_seed is not None:
            slv.parameters.random_seed = int(random_seed)
            if do_interleave and effective_workers > 1:
                slv.parameters.interleave_search = True
        elif do_interleave:
            slv.parameters.random_seed = 42
            slv.parameters.interleave_search = True
        return slv

    # Stage 1: Minimize unfilled vehicle seats (Coverage first)
    if unfilled_vars:
        model.minimize(sum(unfilled_vars))
        s1_limit = max(0.05, min(_remaining(), max(0.25, total_time_budget * 0.3)))
        solver1 = _new_seeded_solver(s1_limit, interleave=False)
        m_proto = model.Proto()
        m_vars = m_proto.variables
        all_u_nonneg = True
        for v in unfilled_vars:
            v_dom = m_vars[v.Index()].domain
            if len(v_dom) == 0 or int(v_dom[0]) < 0:
                all_u_nonneg = False
                break
        if all_u_nonneg and cp_model.CpSolver.Solve is _ORIG_CP_SOLVER_SOLVE:
            zero_cb = _ZeroObjectiveStopCallback()
            status1 = int(solver1.Solve(model, zero_cb))
        else:
            status1 = int(solver1.Solve(model))
        s1_found = status1 in (cp_model.OPTIMAL, cp_model.FEASIBLE)
        best_unfilled = round(solver1.ObjectiveValue()) if s1_found else -1
        s1_is_opt = (status1 == cp_model.OPTIMAL) or (
            s1_found and all_u_nonneg and best_unfilled == 0
        )
        if stage1_optimal_out is not None:
            stage1_optimal_out.clear()
            stage1_optimal_out.append(s1_is_opt)
        if not s1_found:
            _record_s3()
            return status1, solver1
        best_solver = solver1
        all_optimal = s1_is_opt
        locked_best_u = best_unfilled
        model.add(sum(unfilled_vars) <= best_unfilled)

    # Stage 2: Minimize missed weekend rest subject to locked coverage
    if wknd_slack_vars:
        stage1_wknd = (
            sum(best_solver.Value(var) for var in wknd_slack_vars)
            if best_solver is not None
            else None
        )
        if stage1_wknd == 0:
            # Non-negative slack vars already at exact global minimum 0.
            locked_best_wknd = 0
            model.add(sum(wknd_slack_vars) == 0)
        elif best_solver is None or _remaining() > 0.05:
            if best_solver is not None:
                _apply_hints(best_solver)
            model.minimize(sum(wknd_slack_vars))
            rem_s2 = _remaining() if best_solver is not None else total_time_budget
            s2_limit = max(0.05, min(rem_s2, max(0.25, rem_s2 * 0.45)))
            solver2 = _new_seeded_solver(s2_limit)
            status2 = int(solver2.Solve(model))
            if status2 in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                best_solver = solver2
                all_optimal = all_optimal and (status2 == cp_model.OPTIMAL)
                best_wknd = round(solver2.ObjectiveValue())
                locked_best_wknd = best_wknd
                model.add(sum(wknd_slack_vars) <= best_wknd)
            elif best_solver is None:
                _record_s3()
                return status2, solver2
            else:
                all_optimal = False
                if stage1_wknd is not None:
                    locked_best_wknd = stage1_wknd
                    model.add(sum(wknd_slack_vars) <= stage1_wknd)
        else:
            all_optimal = False
            if stage1_wknd is not None:
                locked_best_wknd = stage1_wknd
                model.add(sum(wknd_slack_vars) <= stage1_wknd)

    # Stage 3: Optimize Tier 2 cap, hard floors, soft mins, targets, rank & tie-breakers
    if lower_terms and (best_solver is None or _remaining() > 0.05):
        use_s3_map = bool(stage3_hint_map)
        if use_s3_map and stage3_hint_map is not None:
            if locked_best_u is not None:
                hint_u = sum(int(stage3_hint_map.get(v, 0)) for v in unfilled_vars)
                if hint_u > locked_best_u:
                    use_s3_map = False
            if use_s3_map and locked_best_wknd is not None and wknd_slack_vars:
                hint_w = sum(int(stage3_hint_map.get(v, 0)) for v in wknd_slack_vars)
                if hint_w > locked_best_wknd:
                    use_s3_map = False
        if use_s3_map and stage3_hint_map is not None:
            model.clear_hints()
            for var, h_val in stage3_hint_map.items():
                model.add_hint(var, int(h_val))
        elif best_solver is not None:
            _apply_hints(best_solver)
        model.maximize(sum(lower_terms))
        rem_s3 = _remaining() if best_solver is not None else total_time_budget
        solver3 = _new_seeded_solver(
            max(0.05, min(rem_s3, total_time_budget)),
            interleave=use_s3_map and effective_workers > 1,
        )
        status3 = int(solver3.Solve(model))
        if status3 in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            stage3_ok = True
            best_solver = solver3
            all_optimal = all_optimal and (status3 == cp_model.OPTIMAL)
        elif best_solver is None:
            _record_s3()
            return status3, solver3
        else:
            all_optimal = False
    elif lower_terms and best_solver is not None:
        all_optimal = False

    if best_solver is None:
        # Degenerate empty-objective model: run once to check feasibility.
        fallback_solver = _new_seeded_solver(total_time_budget)
        fallback_status = int(fallback_solver.Solve(model))
        if not lower_terms:
            stage3_ok = fallback_status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
        _record_s3()
        return fallback_status, fallback_solver

    _record_s3()
    return (
        int(cp_model.OPTIMAL) if all_optimal else int(cp_model.FEASIBLE),
        best_solver,
    )


def _coerce_vehicle_orm(
    v: VehicleSpecORM | VehicleSpec, idx: int = 0
) -> VehicleSpecORM:
    if isinstance(v, VehicleSpecORM):
        return v
    return VehicleSpecORM.from_domain(v, display_order=idx)


def _coerce_vehicle_domain(v: VehicleSpecORM | VehicleSpec) -> VehicleSpec:
    if isinstance(v, VehicleSpec):
        return v
    dom = v.to_domain()
    if hasattr(v, "_crew_size_override"):
        _set_vehicle_crew_size_attr(dom, v._crew_size_override)
    return dom


def _coerce_driver_orm(
    d: DriverProfileORM | DriverProfile,
    idx: int = 0,
    valid_vehicle_ids: set[str] | None = None,
) -> DriverProfileORM:
    if isinstance(d, DriverProfileORM):
        return d
    return DriverProfileORM.from_domain(
        d, roster_order=idx, valid_vehicle_ids=valid_vehicle_ids
    )


def _coerce_driver_domain(d: DriverProfileORM | DriverProfile) -> DriverProfile:
    if isinstance(d, DriverProfile):
        return d
    dom = d.to_domain()
    if hasattr(d, "_two_person_qualified_override"):
        _set_driver_qualified_attr(dom, d._two_person_qualified_override)
    if hasattr(d, "_fill_in_override"):
        _set_driver_fill_in_attr(dom, d._fill_in_override)
    return dom


def _coerce_system_params_orm(
    sp: SystemConstraintParamsORM | SystemConstraintParams | None,
) -> SystemConstraintParamsORM:
    if sp is None:
        return SystemConstraintParamsORM.from_domain(SystemConstraintParams())
    if isinstance(sp, SystemConstraintParamsORM):
        return sp
    return SystemConstraintParamsORM.from_domain(sp)


def _coerce_system_params_domain(
    sp: SystemConstraintParamsORM | SystemConstraintParams | None,
) -> SystemConstraintParams:
    if sp is None:
        return SystemConstraintParams()
    if isinstance(sp, SystemConstraintParams):
        return sp
    return sp.to_domain()


def _coerce_cycle_dates_orm(
    cd: CycleDateConfigORM | CycleDateConfig | None,
) -> CycleDateConfigORM:
    if cd is None:
        return CycleDateConfigORM.from_domain(CycleDateConfig())
    if isinstance(cd, CycleDateConfigORM):
        return cd
    return CycleDateConfigORM.from_domain(cd)


def _coerce_cycle_dates_domain(
    cd: CycleDateConfigORM | CycleDateConfig | None,
) -> CycleDateConfig:
    if cd is None:
        return CycleDateConfig()
    if isinstance(cd, CycleDateConfig):
        return cd
    return cd.to_domain()


def _coerce_solver_config_orm(
    cfg: SolverConfigORM | SolverConfig | None,
) -> SolverConfigORM:
    if cfg is None:
        return SolverConfigORM.from_domain(SolverConfig())
    if isinstance(cfg, SolverConfigORM):
        return cfg
    return SolverConfigORM.from_domain(cfg)


def _coerce_solver_config_domain(
    cfg: SolverConfigORM | SolverConfig | None,
) -> SolverConfig:
    if cfg is None:
        return SolverConfig()
    if isinstance(cfg, SolverConfig):
        return cfg
    return cfg.to_domain()


def _compute_shift_rank_positions_and_bonuses(
    drivers: Sequence[DriverProfile],
    drv_fill_in: Mapping[str, bool],
    snap_lookup: Mapping[str, DriverRankingSnapshot],
    base_rank_weight: int,
) -> tuple[dict[str, tuple[int, int]], dict[str, int]]:
    """
    Computes `(rank_pos_by_driver, rank_shift_bonus_by_driver)` per shift (`Morning`, `Afternoon`).
    `rank_pos_by_driver[name] = (rank_pos, shift_count)` where `rank_pos` is `1..shift_count` (`1` = top rank).
    `rank_shift_bonus_by_driver[name]` is strictly decreasing from `1..shift_count` when `base_rank_weight > 0`.
    """
    rank_pos_map: dict[str, tuple[int, int]] = {}
    bonus_map: dict[str, int] = {}
    clean_base = max(0, int(base_rank_weight))

    for s in ("Morning", "Afternoon"):
        shift_drivers = [
            d
            for d in drivers
            if d.status.strip().lower() == "active"
            and d.shift_type == s
            and not drv_fill_in.get(d.name, False)
        ]
        if not shift_drivers:
            continue

        def _sort_key(
            drv_item: DriverProfile,
        ) -> tuple[int, int, int, float, float, str]:
            snap = snap_lookup.get(
                normalize_driver_name(drv_item.name).strip().lower()
            ) or snap_lookup.get(drv_item.name.strip().lower())
            if snap is not None:
                return (
                    0,
                    int(snap.final_shift_rank),
                    int(snap.tier),
                    -float(snap.performance_score),
                    -float(snap.attendance_reliability_pct),
                    drv_item.name.lower(),
                )
            return (
                1,
                0 if bool(drv_item.priority_boost) else 1,
                -int(drv_item.avail_days_per_wk),
                0.0,
                0.0,
                drv_item.name.lower(),
            )

        ordered = sorted(shift_drivers, key=_sort_key)
        n_s = len(ordered)
        for pos, d_obj in enumerate(ordered, start=1):
            rank_pos_map[d_obj.name] = (pos, n_s)

        if clean_base <= 0:
            for d_obj in ordered:
                bonus_map[d_obj.name] = 0
        else:
            prev_b = 0
            for pos in range(n_s, 0, -1):
                d_obj = ordered[pos - 1]
                raw_b = max(1, round(clean_base * (n_s - pos + 1) / n_s))
                cur_b = max(prev_b + 1, raw_b)
                bonus_map[d_obj.name] = cur_b
                prev_b = cur_b

    return rank_pos_map, bonus_map


class FleetScheduleSolver:
    """
    Formulates and solves the 14-day, 7-vehicle, 18-driver scheduling problem via CP-SAT,
    supporting both solo (`Crew Size = 1`) and 2-person crew (`Crew Size = 2`) vehicles,
    mid-cycle freeze locking, crew-aware target scaling, consecutive-day / weekend rest
    guardrails, and optional reference schedule anchoring.
    """

    def __init__(
        self,
        fleet: Sequence[VehicleSpecORM | VehicleSpec] | None = None,
        drivers: Sequence[DriverProfileORM | DriverProfile] | None = None,
        system_params: SystemConstraintParamsORM | SystemConstraintParams | None = None,
        cycle_dates: CycleDateConfigORM | CycleDateConfig | None = None,
        config: SolverConfigORM | SolverConfig | None = None,
        previous_result: ScheduleResult | None = None,
        previous_assignments: Sequence[AssignmentRecordORM] | None = None,
        previous_metadata: ActiveScheduleMetadataORM | None = None,
        preceding_published_block: ScheduleResult | None = None,
        ranking_snapshots: Mapping[str, DriverRankingSnapshot] | None = None,
        consistency_reference_blocks: Sequence[ScheduleResult] | None = None,
        ranking_policy_disabled: bool = False,
        ranking_load_error: str | None = None,
        random_seed: int | None = None,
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
        self.fleet: list[VehicleSpec] = [_coerce_vehicle_domain(v) for v in raw_fleet]
        self.drivers: list[DriverProfile] = [
            _coerce_driver_domain(d) for d in raw_drivers
        ]
        self.system_params: SystemConstraintParams = _coerce_system_params_domain(
            raw_sys_params
        )
        self.cycle_dates: CycleDateConfig = _coerce_cycle_dates_domain(raw_cycle_dates)
        self.config: SolverConfig = _coerce_solver_config_domain(raw_config)
        self.preceding_published_block: ScheduleResult | None = (
            preceding_published_block
        )
        self.consistency_reference_blocks: list[ScheduleResult] = (
            list(consistency_reference_blocks)
            if consistency_reference_blocks is not None
            else (
                [preceding_published_block]
                if preceding_published_block is not None
                else []
            )
        )
        self.ranking_snapshots: dict[str, DriverRankingSnapshot] | None = (
            dict(ranking_snapshots) if ranking_snapshots is not None else None
        )
        self.ranking_policy_disabled: bool = bool(ranking_policy_disabled)
        self.ranking_load_error: str | None = (
            str(ranking_load_error) if ranking_load_error else None
        )
        self.random_seed: int | None = (
            int(random_seed) if random_seed is not None else None
        )
        self.last_consistency_diagnostics: ConsistencySolveDiagnostics | None = None

        # Store authoritative SQLAlchemy ORM instances
        self.fleet_orm: list[VehicleSpecORM] = [
            _coerce_vehicle_orm(v, idx) for idx, v in enumerate(raw_fleet)
        ]
        valid_vids = {v.vehicle_id for v in self.fleet_orm}
        self.all_drivers_orm: list[DriverProfileORM] = [
            _coerce_driver_orm(d, idx, valid_vids) for idx, d in enumerate(raw_drivers)
        ]
        self.drivers_orm: list[DriverProfileORM] = [
            d for d in self.all_drivers_orm if d.status.strip().lower() == "active"
        ]
        self.system_params_orm: SystemConstraintParamsORM = _coerce_system_params_orm(
            raw_sys_params
        )
        self.cycle_dates_orm: CycleDateConfigORM = _coerce_cycle_dates_orm(
            raw_cycle_dates
        )
        self.config_orm: SolverConfigORM = _coerce_solver_config_orm(raw_config)

        # Build previous schedule lookup state from database ORM records or previous_result
        self.previous_result = previous_result
        self.previous_grid_lookup: dict[tuple[int, str, str], str] = {}
        self.previous_driver_lookup: dict[tuple[str, int], tuple[str, str]] = {}
        self.has_previous_state: bool = False

        if previous_metadata is not None or previous_assignments is not None:
            horizon = int(self.cycle_dates_orm.cycle_length_days)
            db_grid_lookup: dict[tuple[int, str, str], str] = {}
            db_driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
                (d_orm.name, t): ("OFF", "—")
                for d_orm in self.all_drivers_orm
                for t in range(horizon)
            }

            if (
                previous_metadata is not None
                and previous_metadata.grid_lookup_serialized
            ):
                for k_str, val in previous_metadata.grid_lookup_serialized.items():
                    parts = k_str.split("|")
                    if len(parts) == 3 and parts[0].strip().lstrip("-").isdigit():
                        db_grid_lookup[(int(parts[0]), parts[1], parts[2])] = str(val)

            if (
                previous_metadata is not None
                and previous_metadata.driver_lookup_serialized
            ):
                for (
                    k_str,
                    val_list,
                ) in previous_metadata.driver_lookup_serialized.items():
                    parts = k_str.split("|")
                    if (
                        len(parts) == 2
                        and parts[1].strip().lstrip("-").isdigit()
                        and len(val_list) >= 2
                    ):
                        db_driver_lookup[(parts[0], int(parts[1]))] = (
                            str(val_list[0]),
                            str(val_list[1]),
                        )

            if previous_assignments is not None:
                for a_orm in previous_assignments:
                    t_idx = int(a_orm.day_idx)
                    db_grid_lookup[(t_idx, a_orm.vehicle, a_orm.shift)] = a_orm.driver
                    db_driver_lookup[(a_orm.driver, t_idx)] = (
                        a_orm.shift,
                        a_orm.vehicle,
                    )

            if db_grid_lookup:
                # Fresh DB state overrides any stale session `previous_result` snapshot
                self.has_previous_state = True
                self.previous_grid_lookup = db_grid_lookup
                self.previous_driver_lookup = db_driver_lookup

                inferred_crew_sizes: dict[str, int] = {
                    v.vehicle_id: _get_vehicle_crew_size(v) for v in self.fleet
                }
                prev_active_vids: set[str] = set()
                for (_t_k, v_k, s_k), occ_val in db_grid_lookup.items():
                    if str(s_k).endswith(SEAT_2_SUFFIX):
                        inferred_crew_sizes[v_k] = 2
                    if str(occ_val).strip().upper() != "GROUNDED":
                        prev_active_vids.add(v_k)

                # Keep historically active vehicles active when rebuilding the snapshot so newly
                # grounded/removed vehicles in `self.fleet` do not erase locked DB assignments
                known_vids = {v.vehicle_id for v in self.fleet}
                prev_fleet: list[VehicleSpec] = [
                    VehicleSpec(
                        vehicle_id=v.vehicle_id,
                        status="Active"
                        if v.vehicle_id in prev_active_vids
                        else v.status,
                        shifts_per_day=v.shifts_per_day,
                        grounded_from_day_idx=(
                            None
                            if v.vehicle_id in prev_active_vids
                            else v.grounded_from_day_idx
                        ),
                        crew_size=inferred_crew_sizes.get(v.vehicle_id, v.crew_size),
                    )
                    for v in self.fleet
                ]
                for extra_vid in sorted(prev_active_vids - known_vids):
                    prev_fleet.append(
                        VehicleSpec(
                            vehicle_id=extra_vid,
                            status="Active",
                            shifts_per_day=2,
                            crew_size=inferred_crew_sizes.get(extra_vid, 1),
                        )
                    )

                prev_assigns, prev_clean_grid, prev_drv_lookup = (
                    _rebuild_assignments_and_lookups_from_grid(
                        self.previous_grid_lookup,
                        prev_fleet,
                        self.drivers,
                        self.cycle_dates,
                        vehicle_crew_sizes=inferred_crew_sizes,
                        existing_driver_lookup=self.previous_driver_lookup,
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
                    fleet=prev_fleet,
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

        elif previous_result is not None:
            self.has_previous_state = True
            self.previous_grid_lookup = dict(previous_result.grid_lookup)
            self.previous_driver_lookup = dict(previous_result.driver_lookup)

        self.model = cp_model.CpModel()
        self.x: dict[Any, cp_model.IntVar] = {}
        self.unfilled: dict[Any, cp_model.IntVar] = {}

    @classmethod
    async def from_db_session(
        cls,
        session: AsyncSession,
        previous_result: ScheduleResult | None = None,
        preceding_published_block: ScheduleResult | None = None,
        ranking_snapshots: Mapping[str, DriverRankingSnapshot] | None = None,
        consistency_reference_blocks: Sequence[ScheduleResult] | None = None,
    ) -> FleetScheduleSolver:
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
            preceding_published_block=preceding_published_block,
            ranking_snapshots=ranking_snapshots,
            consistency_reference_blocks=consistency_reference_blocks,
        )

        meta5_orm = await session.get(ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID)
        meta5: dict[str, Any] | None = None
        if meta5_orm is not None and meta5_orm.grid_lookup_serialized:
            raw_meta5 = dict(meta5_orm.grid_lookup_serialized)
            if PAYLOAD_JSON_KEY in raw_meta5:
                try:
                    decoded_meta5 = json.loads(raw_meta5[PAYLOAD_JSON_KEY])
                    if isinstance(decoded_meta5, dict):
                        meta5 = decoded_meta5
                except (TypeError, json.JSONDecodeError):
                    meta5 = None
            else:
                meta5 = raw_meta5
        c_map = (
            dict(meta5.get("vehicle_crew_sizes", {}))
            if isinstance(meta5, dict)
            and isinstance(meta5.get("vehicle_crew_sizes"), dict)
            else _get_vehicle_crew_size_map()
        )
        q_map = (
            dict(meta5.get("driver_two_person_qualified", {}))
            if isinstance(meta5, dict)
            and isinstance(meta5.get("driver_two_person_qualified"), dict)
            else _get_driver_two_person_qualified_map()
        )
        f_map = (
            dict(meta5.get("driver_fill_in", {}))
            if isinstance(meta5, dict) and isinstance(meta5.get("driver_fill_in"), dict)
            else {}
        )
        if isinstance(meta5, dict) and "enable_schedule_consistency" in meta5:
            solver_inst.config.enable_schedule_consistency = bool(
                meta5.get("enable_schedule_consistency", False)
            )
        for v_spec in solver_inst.fleet:
            _set_vehicle_crew_size_attr(
                v_spec, _normalize_crew_size(c_map.get(v_spec.vehicle_id, 1))
            )
        for d_prof in solver_inst.drivers:
            _set_driver_qualified_attr(d_prof, bool(q_map.get(d_prof.name, False)))
            _set_driver_fill_in_attr(d_prof, bool(f_map.get(d_prof.name, False)))
        return solver_inst

    @staticmethod
    def _orm_available_weekdays(d_orm: DriverProfileORM) -> list[int]:
        """Extracts sorted available weekday indices (0..6) from the ORM junction collection."""
        return sorted(int(r.weekday_idx) for r in d_orm.available_weekday_rows)

    @staticmethod
    def _orm_unavailable_days(d_orm: DriverProfileORM) -> list[int]:
        """Extracts sorted unavailable cycle day indices (0..13) from the ORM junction collection."""
        return sorted(int(r.day_idx) for r in d_orm.unavailable_day_rows)

    @staticmethod
    def _orm_preferred_vehicles(d_orm: DriverProfileORM) -> list[str]:
        """Extracts preferred vehicle IDs ordered by `preference_rank` from the ORM junction collection."""
        return [
            r.vehicle_id
            for r in sorted(
                d_orm.preferred_vehicle_rows, key=lambda x: int(x.preference_rank)
            )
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
                prev_drv = self.previous_grid_lookup.get(
                    (day_idx, v_orm.vehicle_id, s), "GROUNDED"
                )
                if not is_synthetic_slot_status(prev_drv):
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
        return bool(grounded_from is not None and day_idx < grounded_from)

    def _compute_scaled_targets(
        self,
        active_day_matrix: dict[tuple[str, int], bool],
        freeze_cutoff: int,
    ) -> dict[str, tuple[int, int, int]]:
        """
        Computes `(effective_target_2wk, effective_target_w1, effective_target_w2)` for each active
        `DriverProfileORM`.
        """
        horizon = int(self.cycle_dates_orm.cycle_length_days)
        scaled: dict[str, tuple[int, int, int]] = {}

        locked_worked: dict[str, int] = {d.name: 0 for d in self.drivers_orm}
        locked_w1: dict[str, int] = {d.name: 0 for d in self.drivers_orm}
        locked_w2: dict[str, int] = {d.name: 0 for d in self.drivers_orm}
        if freeze_cutoff > 0 and self.has_previous_state:
            for d in self.drivers_orm:
                for t in range(min(freeze_cutoff, horizon)):
                    shf, veh = self.previous_driver_lookup.get(
                        (d.name, t), ("OFF", "—")
                    )
                    if is_worked_driver_lookup_entry(shf, veh):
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

            eff_2wk = {
                d.name: max(locked_worked[d.name], int(d.target_2wk))
                for d in shift_drivers
            }
            eff_w1 = {
                d.name: max(locked_w1[d.name], int(d.target_w1)) for d in shift_drivers
            }
            eff_w2 = {
                d.name: max(locked_w2[d.name], int(d.target_w2)) for d in shift_drivers
            }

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

    def solve(
        self,
        anchor_to_reference: bool = False,
        ranking_snapshots: Mapping[str, DriverRankingSnapshot] | None = None,
        *,
        shadow_evaluation: bool = False,
        _precomputed_baseline_bundle: (
            tuple[ScheduleResult, dict[tuple[int, str, str], str], bool]
            | tuple[ScheduleResult, dict[tuple[int, str, str], str], bool, bool]
            | None
        ) = None,
        _pipeline_budget_override: float | None = None,
    ) -> ScheduleResult:
        """
        OR-Tools CP-SAT Solver supporting selective 2-person vehicle crews (`Crew Size = 1 vs 2`),
        mid-cycle freeze lock enforcement (`d < freeze_before_day_idx`), cumulative 2-week & weekly
        shift accounting (`locked_shifts + active_decision_vars`), crew-aware dynamic target scaling
        under mid-cycle vehicle groundings, consecutive-day / weekend rest guardrails across
        the freeze boundary, and optional reference schedule anchoring (`anchor_to_reference`).
        """
        raw_fleet = next(
            (
                val
                for val in (
                    getattr(self, "fleet", None),
                    getattr(self, "_fleet", None),
                    getattr(self, "vehicles", None),
                )
                if val is not None
            ),
            None,
        )
        if raw_fleet is None:
            raw_fleet = st.session_state.get("fleet", get_default_fleet())

        raw_drivers = next(
            (
                val
                for val in (
                    getattr(self, "drivers", None),
                    getattr(self, "_drivers", None),
                    getattr(self, "driver_profiles", None),
                )
                if val is not None
            ),
            None,
        )
        if raw_drivers is None:
            raw_drivers = st.session_state.get("drivers", get_default_drivers())

        fleet: list[VehicleSpec] = [_coerce_vehicle_domain(v) for v in raw_fleet]
        drivers: list[DriverProfile] = [_coerce_driver_domain(d) for d in raw_drivers]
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
        ranking_load_err = getattr(self, "ranking_load_error", None)
        if bool(config.use_rank_priority_mode) and ranking_load_err:
            logger.warning(
                "Solver aborted closed (%s) due to ranking load error: %s",
                STATUS_RANKING_UNAVAILABLE,
                ranking_load_err,
            )
            diag_err: ConsistencySolveDiagnostics | None = None
            if bool(config.enable_schedule_consistency):
                diag_err = ConsistencySolveDiagnostics(
                    consistency_enabled=True,
                    kill_switched=False,
                    rank_mode_active=False,
                    baseline_status="SKIPPED",
                    total_runtime_seconds=0.0,
                    fallback_triggered=False,
                    fallback_reason=str(ranking_load_err),
                    protection_violations=(str(ranking_load_err),),
                )
            self.last_consistency_diagnostics = diag_err
            return ScheduleResult(
                status=STATUS_RANKING_UNAVAILABLE,
                objective_value=0.0,
                solve_time_seconds=0.0,
                fleet=fleet,
                system_params=sys_params,
                cycle_dates=cycle_dates,
                driver_profiles=drivers,
                assignments=[],
                grid_lookup={},
                driver_lookup={},
                config=config,
                consistency_diagnostics=diag_err,
            )
        prev_result: ScheduleResult | None = getattr(
            self, "previous_result", None
        ) or getattr(self, "_previous_result", None)

        num_days = int(cycle_dates.cycle_length_days)
        day_labels = cycle_dates.day_labels
        requested_freeze = max(0, min(int(config.freeze_before_day_idx), num_days))

        # Fallback to active published schedule if freeze_before_day_idx > 0 and prev_result was omitted
        if requested_freeze > 0 and prev_result is None:
            primary_sched = st.session_state.get("schedule_result")
            if isinstance(primary_sched, ScheduleResult):
                prev_result = primary_sched

        preceding_block: ScheduleResult | None = getattr(
            self, "preceding_published_block", None
        )
        ref_blocks_for_lock: list[ScheduleResult] = list(
            getattr(self, "consistency_reference_blocks", []) or []
        )
        locked_state = extract_locked_cycle_state(
            lock_source=prev_result,
            fleet=fleet,
            drivers=drivers,
            num_days=num_days,
            freeze_before_day_idx=requested_freeze,
            preceding_block=preceding_block,
            cycle_dates=cycle_dates,
            reference_blocks=ref_blocks_for_lock,
        )
        freeze_cutoff = locked_state.freeze_cutoff
        shifts_tuple = ("Morning", "Afternoon")

        # Align full-cycle or pre-cutoff vehicle grounding with `freeze_cutoff > 0` so locked
        # shifts on days `0 <= t < freeze_cutoff` are preserved (never erased on rebuild) and
        # counted once across locked days while days `t >= freeze_cutoff` remain grounded.
        if freeze_cutoff > 0 and prev_result is not None:
            aligned_fleet: list[VehicleSpec] = []
            for v_spec in fleet:
                v_copy = VehicleSpec(
                    vehicle_id=v_spec.vehicle_id,
                    status=v_spec.status,
                    shifts_per_day=v_spec.shifts_per_day,
                    grounded_from_day_idx=v_spec.grounded_from_day_idx,
                    crew_size=v_spec.crew_size,
                )
                if not v_copy.is_active:
                    last_locked_active_day = -1
                    for t in range(freeze_cutoff):
                        has_locked_occ = any(
                            (t, v_copy.vehicle_id, _shift_key_for_seat(s, seat))
                            in locked_state.locked_slot_occupants
                            for s in shifts_tuple
                            for seat in (1, 2)
                        )
                        has_non_grounded_prev = any(
                            (t, v_copy.vehicle_id, _shift_key_for_seat(s, seat))
                            in prev_result.grid_lookup
                            and str(
                                prev_result.grid_lookup[
                                    (t, v_copy.vehicle_id, _shift_key_for_seat(s, seat))
                                ]
                            )
                            .strip()
                            .upper()
                            != "GROUNDED"
                            for s in shifts_tuple
                            for seat in (1, 2)
                        )
                        if has_locked_occ or has_non_grounded_prev:
                            last_locked_active_day = t
                    if last_locked_active_day >= 0:
                        min_grounded_from = last_locked_active_day + 1
                        if (
                            v_copy.grounded_from_day_idx is None
                            or int(v_copy.grounded_from_day_idx) < min_grounded_from
                        ):
                            v_copy.grounded_from_day_idx = min_grounded_from
                aligned_fleet.append(v_copy)
            fleet = aligned_fleet

        # Resolve crew sizes, driver 2-person qualifications, and fill-in flags
        veh_crew_sizes: dict[str, int] = {
            v.vehicle_id: _get_vehicle_crew_size(v, result=prev_result) for v in fleet
        }
        drv_qualified: dict[str, bool] = {
            d.name: _is_driver_two_person_qualified(d, result=prev_result)
            for d in drivers
        }
        drv_fill_in: dict[str, bool] = {
            d.name: _is_driver_fill_in(d, result=prev_result) for d in drivers
        }
        for v in fleet:
            _set_vehicle_crew_size_attr(v, veh_crew_sizes[v.vehicle_id])
        for d in drivers:
            _set_driver_qualified_attr(d, drv_qualified[d.name])
            _set_driver_fill_in_attr(d, drv_fill_in[d.name])

        # Determine required seats per (vehicle, day) — preserving Seat 2 on locked days
        # (including removed drivers on Seat 2 even after a 2->1 crew downgrade)
        seats_by_veh_day: dict[tuple[int, int], tuple[int, ...]] = {}
        for v_idx, v_spec in enumerate(fleet):
            v_id = v_spec.vehicle_id
            c_size = veh_crew_sizes.get(v_id, 1)
            for t in range(num_days):
                if t < freeze_cutoff:
                    had_seat2 = False
                    for s in shifts_tuple:
                        s2_slot = (t, v_id, _shift_key_for_seat(s, 2))
                        if s2_slot in locked_state.locked_slot_occupants:
                            had_seat2 = True
                            break
                        if (
                            prev_result is not None
                            and s2_slot in prev_result.grid_lookup
                        ):
                            prev_s2 = str(
                                prev_result.grid_lookup.get(s2_slot, "")
                            ).strip()
                            if prev_s2 and (
                                not is_synthetic_slot_status(prev_s2)
                                or _is_called_out_cell(prev_s2)
                            ):
                                had_seat2 = True
                                break
                    seats_by_veh_day[(v_idx, t)] = (
                        (1, 2) if (c_size == 2 or had_seat2) else (1,)
                    )
                else:
                    seats_by_veh_day[(v_idx, t)] = (1, 2) if c_size == 2 else (1,)

        any_two_person_active = any(
            veh_crew_sizes.get(v.vehicle_id, 1) == 2
            and any(v.is_active_on_day(t) for t in range(freeze_cutoff, num_days))
            for v in fleet
        )

        raw_snapshots = (
            ranking_snapshots
            if ranking_snapshots is not None
            else getattr(self, "ranking_snapshots", None)
        )
        policy_disabled = bool(getattr(self, "ranking_policy_disabled", False))
        snap_lookup = (
            _build_ranking_snapshot_lookup(raw_snapshots)
            if (config.use_rank_priority_mode and not policy_disabled and raw_snapshots)
            else {}
        )
        rank_mode_active = bool(
            config.use_rank_priority_mode and not policy_disabled and snap_lookup
        )
        rank_pos_by_driver: dict[str, tuple[int, int]] = {}
        rank_shift_bonus_by_driver: dict[str, int] = {}
        if rank_mode_active:
            rank_pos_by_driver, rank_shift_bonus_by_driver = (
                _compute_shift_rank_positions_and_bonuses(
                    drivers=drivers,
                    drv_fill_in=drv_fill_in,
                    snap_lookup=snap_lookup,
                    base_rank_weight=int(config.weight_rank_priority_bonus),
                )
            )

        scaled_targets = compute_crew_aware_scaled_targets(
            fleet=fleet,
            drivers=drivers,
            veh_crew_sizes=veh_crew_sizes,
            locked_state=locked_state,
            num_days=num_days,
            cycle_dates=cycle_dates,
            ranking_snapshots=raw_snapshots if rank_mode_active else None,
            use_rank_priority_mode=rank_mode_active,
        )

        total_time_budget = max(1.0, float(config.time_limit_seconds))
        worker_limit = get_solver_num_workers_limit()
        effective_workers = max(1, min(int(config.num_search_workers), worker_limit))

        active_fill_in_drivers = [
            drv
            for drv in drivers
            if drv.status.strip().lower() == "active"
            and drv_fill_in.get(drv.name, False)
        ]

        def _run_pass2_fill_in_on_grid(
            raw_grid_in: dict[tuple[int, str, str], str],
            pass2_time_budget: float,
        ) -> tuple[dict[tuple[int, str, str], str], int, int | None, bool, float]:
            """Runs Pass 2 fill-in CP-SAT on remaining OPEN seats in `raw_grid_in`."""
            out_grid = dict(raw_grid_in)
            open_slots: list[tuple[int, int, str, int]] = []
            for day_idx, _, _, _ in day_labels:
                if day_idx < freeze_cutoff:
                    continue
                for v_idx, v_spec in enumerate(fleet):
                    if not v_spec.is_active_on_day(day_idx):
                        continue
                    v_id = v_spec.vehicle_id
                    for s in shifts_tuple:
                        for seat in seats_by_veh_day[(v_idx, day_idx)]:
                            s_key = _shift_key_for_seat(s, seat)
                            if out_grid.get((day_idx, v_id, s_key)) == OPEN_SHIFT_LABEL:
                                open_slots.append((v_idx, day_idx, s, seat))

            rem_unfilled = len(open_slots)
            p2_status: int | None = None
            p2_skipped = False
            p2_obj_delta = 0.0

            if not open_slots or not active_fill_in_drivers:
                return out_grid, rem_unfilled, p2_status, p2_skipped, p2_obj_delta

            if pass2_time_budget <= 0.05:
                p2_skipped = True
                logger.warning(
                    "Skipping Pass 2 fill-in CP-SAT solve (remaining time budget %.3fs exhausted); "
                    "keeping Pass 1 assignments with %d open seat(s).",
                    max(0.0, pass2_time_budget),
                    len(open_slots),
                )
                return out_grid, rem_unfilled, p2_status, p2_skipped, p2_obj_delta

            model2 = cp_model.CpModel()
            work2: dict[tuple[int, int], cp_model.IntVar] = {}
            x2: dict[tuple[int, int], cp_model.IntVar] = {}
            u2: dict[int, cp_model.IntVar] = {}

            for f_idx in range(len(active_fill_in_drivers)):
                for t in range(num_days):
                    work2[(f_idx, t)] = model2.new_bool_var(f"p2_work_f{f_idx}_t{t}")

            for slot_idx in range(len(open_slots)):
                u2[slot_idx] = model2.new_bool_var(f"p2_unfilled_s{slot_idx}")
                for f_idx in range(len(active_fill_in_drivers)):
                    x2[(f_idx, slot_idx)] = model2.new_bool_var(
                        f"p2_x_f{f_idx}_s{slot_idx}"
                    )

            slots_by_day: dict[int, list[int]] = {}
            for slot_idx, (_, slot_t, _, _) in enumerate(open_slots):
                slots_by_day.setdefault(slot_t, []).append(slot_idx)

            for f_idx, drv in enumerate(active_fill_in_drivers):
                for t in range(num_days):
                    if t < freeze_cutoff:
                        locked_w = int(
                            locked_state.locked_driver_work.get((drv.name, t), 0)
                        )
                        model2.add(work2[(f_idx, t)] == locked_w)
                    else:
                        day_slot_idxs = slots_by_day.get(t, [])
                        if day_slot_idxs:
                            model2.add(
                                work2[(f_idx, t)]
                                == sum(x2[(f_idx, s_i)] for s_i in day_slot_idxs)
                            )
                        else:
                            model2.add(work2[(f_idx, t)] == 0)

            for slot_idx, (v_idx, slot_t, _slot_s, _) in enumerate(open_slots):
                v_id = fleet[v_idx].vehicle_id
                c_size = veh_crew_sizes.get(v_id, 1)
                slot_wkday = calendar_weekday_idx(cycle_dates.week1_start, slot_t)
                for f_idx, drv in enumerate(active_fill_in_drivers):
                    disallow = (
                        slot_wkday not in drv.available_weekdays
                        or slot_t in drv.unavailable_days
                        or (c_size == 2 and not drv_qualified.get(drv.name, False))
                    )
                    if disallow:
                        model2.add(x2[(f_idx, slot_idx)] == 0)

                model2.add(
                    sum(
                        x2[(f_idx, slot_idx)]
                        for f_idx in range(len(active_fill_in_drivers))
                    )
                    + u2[slot_idx]
                    == 1
                )

            obj2_terms: list[Any] = []
            for slot_idx in range(len(open_slots)):
                obj2_terms.append(u2[slot_idx] * (-10_000_000))

            raw_pref_weight = max(0, int(config.weight_preferred_vehicle))
            scaled_pref_top = (
                max(1, raw_pref_weight // 16)
                if raw_pref_weight >= 16
                else raw_pref_weight
            )

            for f_idx, drv in enumerate(active_fill_in_drivers):
                locked_w1 = int(locked_state.locked_w1_counts.get(drv.name, 0))
                locked_w2 = int(locked_state.locked_w2_counts.get(drv.name, 0))
                unlocked_w1_days = [
                    t for t in range(min(7, freeze_cutoff), min(7, num_days))
                ]
                unlocked_w2_days = [
                    t for t in range(max(7, freeze_cutoff), min(14, num_days))
                ]

                w1_sum = locked_w1 + sum(work2[(f_idx, t)] for t in unlocked_w1_days)
                w2_sum = locked_w2 + sum(work2[(f_idx, t)] for t in unlocked_w2_days)
                eff_max_w1 = max(int(drv.max_wkly), locked_w1)
                eff_max_w2 = max(int(drv.max_wkly), locked_w2)
                model2.add(w1_sum <= min(7, eff_max_w1))
                if num_days > 7:
                    model2.add(w2_sum <= min(num_days - 7, eff_max_w2))

                add_hard_driver_weekend_and_no_gaps_constraints(
                    model2,
                    work_by_day={t: work2[(f_idx, t)] for t in range(num_days)},
                    drv=drv,
                    cycle_dates=cycle_dates,
                    locked_state=locked_state,
                    var_prefix=f"p2_f{f_idx}",
                )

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
                            model2.add(
                                sum(
                                    work2[(f_idx, start_t + k)]
                                    for k in range(window_len)
                                )
                                <= MAX_CONSECUTIVE_DAYS_LIMIT
                            )

                prior_streak = int(
                    locked_state.prior_cycle_trailing_streak.get(drv.name, 0)
                )
                if prior_streak > 0:
                    rem_allowed = max(0, MAX_CONSECUTIVE_DAYS_LIMIT - prior_streak)
                    span_in_cur = rem_allowed + 1
                    if span_in_cur <= num_days and (span_in_cur - 1) >= freeze_cutoff:
                        model2.add(
                            sum(work2[(f_idx, t)] for t in range(span_in_cur))
                            <= rem_allowed
                        )

                pre_cutoff_streak = int(
                    locked_state.pre_cutoff_consecutive_streak.get(drv.name, 0)
                )
                if (
                    pre_cutoff_streak >= MAX_CONSECUTIVE_DAYS_LIMIT
                    and freeze_cutoff < num_days
                ):
                    model2.add(work2[(f_idx, freeze_cutoff)] == 0)

                if (
                    consec_cap < MAX_CONSECUTIVE_DAYS_LIMIT
                    and num_days >= consec_cap + 1
                ):
                    for start_t in range(num_days - consec_cap):
                        end_t = start_t + consec_cap
                        if end_t >= freeze_cutoff:
                            excess_c = model2.new_bool_var(
                                f"p2_ex_consec_f{f_idx}_t{start_t}"
                            )
                            model2.add(
                                sum(
                                    work2[(f_idx, start_t + k)]
                                    for k in range(consec_cap + 1)
                                )
                                <= consec_cap + excess_c
                            )
                            obj2_terms.append(excess_c * (-4_500))

                consec_weight = (
                    min(800, max(300, int(config.weight_consecutive_days) * 8))
                    if drv.require_consecutive_days
                    else min(150, int(config.weight_consecutive_days))
                )
                if consec_weight > 0:
                    for t in range(max(0, freeze_cutoff - 1), num_days - 1):
                        both_work = model2.new_bool_var(f"p2_adj_f{f_idx}_t{t}")
                        model2.add_bool_and(
                            [work2[(f_idx, t)], work2[(f_idx, t + 1)]]
                        ).only_enforce_if(both_work)
                        model2.add_bool_or(
                            [work2[(f_idx, t)].Not(), work2[(f_idx, t + 1)].Not()]
                        ).only_enforce_if(both_work.Not())
                        obj2_terms.append(both_work * consec_weight)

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

                for slot_idx, (v_idx, _, slot_s, _) in enumerate(open_slots):
                    v_id = fleet[v_idx].vehicle_id
                    c_size = veh_crew_sizes.get(v_id, 1)

                    shift_pref_bonus = 1_000 if drv.shift_type == slot_s else 0
                    pref_bonus = 0
                    if scaled_pref_top > 0 and v_id in active_pref_list:
                        rank_idx = active_pref_list.index(v_id)
                        pref_bonus = max(1, scaled_pref_top // (rank_idx + 1))
                    qual_capacity_bonus = 0
                    if is_qual and any_two_person_active:
                        qual_capacity_bonus = 450 if c_size == 2 else -250

                    slot_weight = shift_pref_bonus + pref_bonus + qual_capacity_bonus
                    if slot_weight != 0:
                        obj2_terms.append(x2[(f_idx, slot_idx)] * slot_weight)

                if config.preserve_existing_schedule and prev_result is not None:
                    w_day_keep = min(450, max(50, int(config.weight_day_work_change)))
                    w_veh_keep = min(
                        650,
                        max(100, int(config.weight_unaffected_vehicle_change) // 2),
                    )
                    for t, day_slot_idxs in slots_by_day.items():
                        if t < freeze_cutoff:
                            continue
                        prev_shf, prev_veh = prev_result.driver_lookup.get(
                            (drv.name, t), ("OFF", "—")
                        )
                        if is_worked_driver_lookup_entry(prev_shf, prev_veh):
                            obj2_terms.append(work2[(f_idx, t)] * w_day_keep)
                            norm_prev_shf = normalize_raw_shift(prev_shf)
                            for slot_idx in day_slot_idxs:
                                v_idx, _, slot_s, _ = open_slots[slot_idx]
                                if (
                                    fleet[v_idx].vehicle_id == prev_veh
                                    and slot_s == norm_prev_shf
                                ):
                                    obj2_terms.append(
                                        x2[(f_idx, slot_idx)] * w_veh_keep
                                    )
                        else:
                            obj2_terms.append(
                                (1 - work2[(f_idx, t)]) * (w_day_keep // 2)
                            )

            model2.maximize(sum(obj2_terms))

            cp_solver2 = cp_model.CpSolver()
            cp_solver2.parameters.max_time_in_seconds = max(
                0.05, float(pass2_time_budget)
            )
            cp_solver2.parameters.num_search_workers = effective_workers
            if self.random_seed is not None:
                cp_solver2.parameters.random_seed = int(self.random_seed)
                if effective_workers > 1:
                    cp_solver2.parameters.interleave_search = True
            p2_status = cp_solver2.Solve(model2)

            if p2_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                for slot_idx, (v_idx, slot_t, slot_s, slot_seat) in enumerate(
                    open_slots
                ):
                    for f_idx, drv in enumerate(active_fill_in_drivers):
                        if cp_solver2.Value(x2[(f_idx, slot_idx)]) == 1:
                            s_key = _shift_key_for_seat(slot_s, slot_seat)
                            out_grid[(slot_t, fleet[v_idx].vehicle_id, s_key)] = (
                                drv.name
                            )
                            rem_unfilled -= 1
                            break
                pass1_open_offset = (
                    0 if rank_mode_active else len(open_slots) * 10_000_000
                )
                p2_obj_delta = float(cp_solver2.ObjectiveValue()) + pass1_open_offset
            elif p2_status in (cp_model.INFEASIBLE, cp_model.MODEL_INVALID):
                logger.warning(
                    "Pass 2 fill-in CP-SAT solve returned %s; keeping Pass 1 assignments with %d open seat(s).",
                    cp_solver2.StatusName(p2_status),
                    len(open_slots),
                )
            else:
                logger.warning(
                    "Pass 2 fill-in CP-SAT solve did not find a solution (status=%s); keeping Pass 1 assignments.",
                    cp_solver2.StatusName(p2_status),
                )

            return out_grid, rem_unfilled, p2_status, p2_skipped, p2_obj_delta

        def _solve_existing_pipeline(
            pipeline_time_budget: float,
        ) -> tuple[ScheduleResult, dict[tuple[int, str, str], str], bool, bool]:
            """Executes the unmodified existing Pass 1 + Pass 2 CP-SAT solver verbatim."""
            t_pipe_start = time.perf_counter()
            p2_reserve_base = (
                min(0.75, max(0.25, pipeline_time_budget * 0.12))
                if (active_fill_in_drivers and pipeline_time_budget >= 1.0)
                else 0.0
            )
            pass1_time_budget = max(0.20, pipeline_time_budget - p2_reserve_base)
            model = cp_model.CpModel()
            self.model = model

            # Decision Variables: x[(d_idx, v_idx, t, s, seat)] in {0, 1}
            x: dict[tuple[int, int, int, str, int], cp_model.IntVar] = {}
            work: dict[tuple[int, int], cp_model.IntVar] = {}
            unfilled: dict[tuple[int, int, str, int], cp_model.IntVar] = {}
            self.x = x
            self.unfilled = unfilled

            for d_idx in range(len(drivers)):
                for t in range(num_days):
                    work[(d_idx, t)] = model.new_bool_var(f"work_d{d_idx}_t{t}")

            for v_idx, v_spec in enumerate(fleet):
                for t in range(num_days):
                    seats_for_vt = seats_by_veh_day[(v_idx, t)]
                    for s in shifts_tuple:
                        for seat in seats_for_vt:
                            for d_idx in range(len(drivers)):
                                x[(d_idx, v_idx, t, s, seat)] = model.new_bool_var(
                                    f"x_d{d_idx}_v{v_idx}_t{t}_{s}_seat{seat}"
                                )

            current_fleet_ids: set[str] = {v.vehicle_id for v in fleet}
            locked_current_fleet_count: dict[tuple[str, int], int] = {}
            for (lt, lv, _ls), occ_drv in locked_state.locked_slot_occupants.items():
                if lv in current_fleet_ids:
                    locked_current_fleet_count[(occ_drv, lt)] = (
                        locked_current_fleet_count.get((occ_drv, lt), 0) + 1
                    )

            # 1. Hard Constraint — Single Shift Per Driver Per Day & Mid-Cycle Locked Work Clamping
            for d_idx, drv in enumerate(drivers):
                is_drv_active = drv.status.strip().lower() == "active"
                is_drv_fill_in = drv_fill_in.get(drv.name, False)
                for t in range(num_days):
                    day_vars = [
                        x[(d_idx, v_idx, t, s, seat)]
                        for v_idx in range(len(fleet))
                        for s in shifts_tuple
                        for seat in seats_by_veh_day[(v_idx, t)]
                    ]
                    if t < freeze_cutoff:
                        locked_w = int(
                            locked_state.locked_driver_work.get((drv.name, t), 0)
                        )
                        fleet_locked_w = int(
                            locked_current_fleet_count.get((drv.name, t), 0)
                        )
                        model.add(work[(d_idx, t)] == locked_w)
                        model.add(sum(day_vars) == fleet_locked_w)
                    else:
                        model.add(work[(d_idx, t)] == sum(day_vars))
                        if not is_drv_active or is_drv_fill_in:
                            model.add(work[(d_idx, t)] == 0)

            # 2. Coverage, Mid-Cycle Slot Lock, Availability & 2-Person Qualification Gate
            for t in range(num_days):
                is_locked_day = t < freeze_cutoff
                day_wkday = calendar_weekday_idx(cycle_dates.week1_start, t)
                for v_idx, v_spec in enumerate(fleet):
                    v_id = v_spec.vehicle_id
                    c_size = veh_crew_sizes.get(v_id, 1)
                    seats_for_vt = seats_by_veh_day[(v_idx, t)]

                    for s in shifts_tuple:
                        for seat in seats_for_vt:
                            s_key = _shift_key_for_seat(s, seat)
                            slot_driver_vars = [
                                x[(d_idx, v_idx, t, s, seat)]
                                for d_idx in range(len(drivers))
                            ]

                            if is_locked_day:
                                locked_drv_name = (
                                    locked_state.locked_slot_occupants.get(
                                        (t, v_id, s_key)
                                    )
                                )
                                matched_d_idx = next(
                                    (
                                        idx
                                        for idx, d_obj in enumerate(drivers)
                                        if locked_drv_name is not None
                                        and d_obj.name == locked_drv_name
                                    ),
                                    None,
                                )
                                for d_idx in range(len(drivers)):
                                    model.add(
                                        x[(d_idx, v_idx, t, s, seat)]
                                        == (1 if d_idx == matched_d_idx else 0)
                                    )
                                continue

                            if not v_spec.is_active_on_day(t):
                                for d_idx in range(len(drivers)):
                                    model.add(x[(d_idx, v_idx, t, s, seat)] == 0)
                                continue

                            for d_idx, drv in enumerate(drivers):
                                disallow = (
                                    drv.status.strip().lower() != "active"
                                    or drv_fill_in.get(drv.name, False)
                                    or (
                                        config.strict_shift_type and drv.shift_type != s
                                    )
                                    or day_wkday not in drv.available_weekdays
                                    or t in drv.unavailable_days
                                    or (
                                        c_size == 2
                                        and not drv_qualified.get(drv.name, False)
                                    )
                                )
                                if disallow:
                                    model.add(x[(d_idx, v_idx, t, s, seat)] == 0)

                            u_var = model.new_bool_var(
                                f"unfilled_v{v_idx}_t{t}_{s}_seat{seat}"
                            )
                            unfilled[(v_idx, t, s, seat)] = u_var
                            model.add(sum(slot_driver_vars) + u_var == 1)

            # 3. Cumulative Shift Accounting, Consecutive-Day & Weekend Guardrails, and Equity Objectives
            obj_terms: list[Any] = []
            wknd_slack_vars: list[cp_model.IntVar] = []
            aux_hint_fns: list[
                tuple[cp_model.IntVar, Callable[[Mapping[tuple[int, int], int]], int]]
            ] = []

            def _reg_excess(
                avar: cp_model.IntVar,
                cnt_fn: Callable[[Mapping[tuple[int, int], int]], int],
                cap_val: int,
            ) -> None:
                def _eval(wm: Mapping[tuple[int, int], int]) -> int:
                    return max(0, cnt_fn(wm) - cap_val)

                aux_hint_fns.append((avar, _eval))

            def _reg_short(
                avar: cp_model.IntVar,
                cnt_fn: Callable[[Mapping[tuple[int, int], int]], int],
                req_val: int,
            ) -> None:
                def _eval(wm: Mapping[tuple[int, int], int]) -> int:
                    return max(0, req_val - cnt_fn(wm))

                aux_hint_fns.append((avar, _eval))

            def _reg_abs_dev(
                avar: cp_model.IntVar,
                sq_var: cp_model.IntVar,
                cnt_fn: Callable[[Mapping[tuple[int, int], int]], int],
                tgt_val: int,
            ) -> None:
                def _eval_abs(wm: Mapping[tuple[int, int], int]) -> int:
                    return abs(cnt_fn(wm) - tgt_val)

                def _eval_sq(wm: Mapping[tuple[int, int], int]) -> int:
                    diff = cnt_fn(wm) - tgt_val
                    return diff * diff

                aux_hint_fns.append((avar, _eval_abs))
                aux_hint_fns.append((sq_var, _eval_sq))

            def _reg_bstart(
                avar: cp_model.IntVar,
                di: int,
                tt: int,
                wy: int,
            ) -> None:
                def _eval(wm: Mapping[tuple[int, int], int]) -> int:
                    if tt == 0:
                        return 0 if wy == 1 else wm[(di, 0)]
                    return 1 if (wm[(di, tt)] == 1 and wm[(di, tt - 1)] == 0) else 0

                aux_hint_fns.append((avar, _eval))

            def _reg_consec_ex(
                avar: cp_model.IntVar,
                di: int,
                st: int,
                cc: int,
            ) -> None:
                def _eval(wm: Mapping[tuple[int, int], int]) -> int:
                    return 1 if sum(wm[(di, st + k)] for k in range(cc + 1)) > cc else 0

                aux_hint_fns.append((avar, _eval))

            def _reg_adj(
                avar: cp_model.IntVar,
                di: int,
                tt: int,
            ) -> None:
                def _eval(wm: Mapping[tuple[int, int], int]) -> int:
                    return 1 if (wm[(di, tt)] == 1 and wm[(di, tt + 1)] == 1) else 0

                aux_hint_fns.append((avar, _eval))

            if not rank_mode_active:
                for u_var in unfilled.values():
                    obj_terms.append(u_var * (-10_000_000))

            max_30d = max(
                (
                    int(d.last_30_days_shifts)
                    for d in drivers
                    if not drv_fill_in.get(d.name, False)
                ),
                default=16,
            )

            for d_idx, drv in enumerate(drivers):
                if drv.status.strip().lower() != "active" or drv_fill_in.get(
                    drv.name, False
                ):
                    continue

                locked_w1 = int(locked_state.locked_w1_counts.get(drv.name, 0))
                locked_w2 = int(locked_state.locked_w2_counts.get(drv.name, 0))
                locked_2wk = int(locked_state.locked_2wk_counts.get(drv.name, 0))

                unlocked_w1_days = [
                    t for t in range(min(7, freeze_cutoff), min(7, num_days))
                ]
                unlocked_w2_days = [
                    t for t in range(max(7, freeze_cutoff), min(14, num_days))
                ]

                w1_sum = locked_w1 + sum(work[(d_idx, t)] for t in unlocked_w1_days)
                w2_sum = locked_w2 + sum(work[(d_idx, t)] for t in unlocked_w2_days)
                tot_sum = locked_2wk + sum(
                    work[(d_idx, t)] for t in range(freeze_cutoff, num_days)
                )
                uw1_tup = tuple(unlocked_w1_days)
                uw2_tup = tuple(unlocked_w2_days)

                def _w1_fn(
                    wm: Mapping[tuple[int, int], int],
                    di: int = d_idx,
                    lw1: int = locked_w1,
                    uw1: tuple[int, ...] = uw1_tup,
                ) -> int:
                    return lw1 + sum(wm[(di, tt)] for tt in uw1)

                def _w2_fn(
                    wm: Mapping[tuple[int, int], int],
                    di: int = d_idx,
                    lw2: int = locked_w2,
                    uw2: tuple[int, ...] = uw2_tup,
                ) -> int:
                    return lw2 + sum(wm[(di, tt)] for tt in uw2)

                def _tot_fn(
                    wm: Mapping[tuple[int, int], int],
                    di: int = d_idx,
                    l2wk: int = locked_2wk,
                    fc: int = freeze_cutoff,
                    nd: int = num_days,
                ) -> int:
                    return l2wk + sum(wm[(di, tt)] for tt in range(fc, nd))

                eff_target_2wk, eff_target_w1, eff_target_w2 = scaled_targets[drv.name]

                if rank_mode_active:
                    snap = snap_lookup.get(
                        normalize_driver_name(drv.name).strip().lower()
                    ) or snap_lookup.get(drv.name.strip().lower())
                    base_max = max(0, int(drv.max_wkly))
                    base_min = min(base_max, max(0, int(drv.min_wkly)))
                    if snap is not None:
                        drv_hard_min = max(0, min(base_max, int(snap.hard_min_wkly)))
                        drv_eff_min = max(
                            drv_hard_min, min(base_max, int(snap.eff_min_wkly))
                        )
                        drv_eff_max = max(
                            drv_eff_min, min(base_max, int(snap.eff_max_wkly))
                        )
                    else:
                        drv_hard_min = max(0, min(base_min, int(drv.hard_min_wkly)))
                        drv_eff_min = base_min
                        drv_eff_max = base_max

                    hard_ceiling_w1 = max(base_max, locked_w1)
                    hard_ceiling_w2 = max(base_max, locked_w2)
                    model.add(w1_sum <= min(7, hard_ceiling_w1))
                    if num_days > 7:
                        model.add(w2_sum <= min(num_days - 7, hard_ceiling_w2))

                    w_tier2_excess = max(0, int(config.weight_tier2_soft_max_excess))
                    soft_max_w1 = max(drv_eff_max, locked_w1)
                    if w_tier2_excess > 0 and soft_max_w1 < min(7, hard_ceiling_w1):
                        t2_ex_w1 = model.new_int_var(0, 7, f"t2_ex_w1_d{d_idx}")
                        model.add(t2_ex_w1 >= w1_sum - soft_max_w1)
                        obj_terms.append(t2_ex_w1 * (-w_tier2_excess))
                        _reg_excess(t2_ex_w1, _w1_fn, soft_max_w1)
                    if num_days > 7:
                        soft_max_w2 = max(drv_eff_max, locked_w2)
                        if w_tier2_excess > 0 and soft_max_w2 < min(
                            num_days - 7, hard_ceiling_w2
                        ):
                            t2_ex_w2 = model.new_int_var(0, 7, f"t2_ex_w2_d{d_idx}")
                            model.add(t2_ex_w2 >= w2_sum - soft_max_w2)
                            obj_terms.append(t2_ex_w2 * (-w_tier2_excess))
                            _reg_excess(t2_ex_w2, _w2_fn, soft_max_w2)

                    w_hard_floor = max(0, int(config.weight_hard_floor_shortfall))
                    hard_floor_w1 = min(drv_hard_min, min(7, hard_ceiling_w1))
                    if w_hard_floor > 0 and hard_floor_w1 > 0:
                        floor_short_w1 = model.new_int_var(
                            0, 7, f"floor_short_w1_d{d_idx}"
                        )
                        model.add(floor_short_w1 >= hard_floor_w1 - w1_sum)
                        obj_terms.append(floor_short_w1 * (-w_hard_floor))
                        _reg_short(floor_short_w1, _w1_fn, hard_floor_w1)
                    if num_days > 7:
                        hard_floor_w2 = min(
                            drv_hard_min, min(num_days - 7, hard_ceiling_w2)
                        )
                        if w_hard_floor > 0 and hard_floor_w2 > 0:
                            floor_short_w2 = model.new_int_var(
                                0, 7, f"floor_short_w2_d{d_idx}"
                            )
                            model.add(floor_short_w2 >= hard_floor_w2 - w2_sum)
                            obj_terms.append(floor_short_w2 * (-w_hard_floor))
                            _reg_short(floor_short_w2, _w2_fn, hard_floor_w2)

                    w_soft_min = max(0, int(config.weight_soft_min_shortfall))
                    soft_min_w1 = min(drv_eff_min, min(7, hard_ceiling_w1))
                    if w_soft_min > 0 and soft_min_w1 > 0:
                        short_w1 = model.new_int_var(0, 7, f"short_w1_d{d_idx}")
                        model.add(short_w1 >= soft_min_w1 - w1_sum)
                        obj_terms.append(short_w1 * (-w_soft_min))
                        _reg_short(short_w1, _w1_fn, soft_min_w1)
                    if num_days > 7:
                        soft_min_w2 = min(
                            drv_eff_min, min(num_days - 7, hard_ceiling_w2)
                        )
                        if w_soft_min > 0 and soft_min_w2 > 0:
                            short_w2 = model.new_int_var(0, 7, f"short_w2_d{d_idx}")
                            model.add(short_w2 >= soft_min_w2 - w2_sum)
                            obj_terms.append(short_w2 * (-w_soft_min))
                            _reg_short(short_w2, _w2_fn, soft_min_w2)
                else:
                    eff_max_w1 = max(int(drv.max_wkly), locked_w1, eff_target_w1)
                    eff_max_w2 = max(int(drv.max_wkly), locked_w2, eff_target_w2)
                    model.add(w1_sum <= min(7, eff_max_w1))
                    if num_days > 7:
                        model.add(w2_sum <= min(num_days - 7, eff_max_w2))

                    eff_min_w1 = min(int(drv.min_wkly), eff_target_w1)
                    eff_min_w2 = min(int(drv.min_wkly), eff_target_w2)
                    if eff_min_w1 > 0:
                        short_w1 = model.new_int_var(0, 7, f"short_w1_d{d_idx}")
                        model.add(short_w1 >= eff_min_w1 - w1_sum)
                        obj_terms.append(short_w1 * (-35_000))
                        _reg_short(short_w1, _w1_fn, eff_min_w1)
                    if num_days > 7 and eff_min_w2 > 0:
                        short_w2 = model.new_int_var(0, 7, f"short_w2_d{d_idx}")
                        model.add(short_w2 >= eff_min_w2 - w2_sum)
                        obj_terms.append(short_w2 * (-35_000))
                        _reg_short(short_w2, _w2_fn, eff_min_w2)

                worked_yday, bstart_vars = (
                    add_hard_driver_weekend_and_no_gaps_constraints(
                        model,
                        work_by_day={t: work[(d_idx, t)] for t in range(num_days)},
                        drv=drv,
                        cycle_dates=cycle_dates,
                        locked_state=locked_state,
                        var_prefix=f"p1_d{d_idx}",
                    )
                )
                for bt, bvar in bstart_vars.items():
                    _reg_bstart(bvar, d_idx, bt, worked_yday)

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
                            model.add(
                                sum(
                                    work[(d_idx, start_t + k)]
                                    for k in range(window_len)
                                )
                                <= MAX_CONSECUTIVE_DAYS_LIMIT
                            )

                prior_streak = int(
                    locked_state.prior_cycle_trailing_streak.get(drv.name, 0)
                )
                if prior_streak > 0:
                    rem_allowed = max(0, MAX_CONSECUTIVE_DAYS_LIMIT - prior_streak)
                    span_in_cur = rem_allowed + 1
                    if span_in_cur <= num_days and (span_in_cur - 1) >= freeze_cutoff:
                        model.add(
                            sum(work[(d_idx, t)] for t in range(span_in_cur))
                            <= rem_allowed
                        )

                pre_cutoff_streak = int(
                    locked_state.pre_cutoff_consecutive_streak.get(drv.name, 0)
                )
                if (
                    pre_cutoff_streak >= MAX_CONSECUTIVE_DAYS_LIMIT
                    and freeze_cutoff < num_days
                ):
                    model.add(work[(d_idx, freeze_cutoff)] == 0)

                if (
                    consec_cap < MAX_CONSECUTIVE_DAYS_LIMIT
                    and num_days >= consec_cap + 1
                ):
                    for start_t in range(num_days - consec_cap):
                        end_t = start_t + consec_cap
                        if end_t >= freeze_cutoff:
                            excess_c = model.new_bool_var(
                                f"ex_consec_d{d_idx}_t{start_t}"
                            )
                            model.add(
                                sum(
                                    work[(d_idx, start_t + k)]
                                    for k in range(consec_cap + 1)
                                )
                                <= consec_cap + excess_c
                            )
                            obj_terms.append(excess_c * (-4_500))
                            _reg_consec_ex(excess_c, d_idx, start_t, consec_cap)

                dev_2wk = model.new_int_var(0, num_days, f"dev2wk_d{d_idx}")
                model.add(dev_2wk >= tot_sum - eff_target_2wk)
                model.add(dev_2wk >= eff_target_2wk - tot_sum)

                dev_2wk_sq = model.new_int_var(
                    0, num_days * num_days, f"dev2wk_sq_d{d_idx}"
                )
                model.add_multiplication_equality(dev_2wk_sq, [dev_2wk, dev_2wk])
                _reg_abs_dev(dev_2wk, dev_2wk_sq, _tot_fn, eff_target_2wk)

                dev_w1 = model.new_int_var(0, 7, f"devw1_d{d_idx}")
                model.add(dev_w1 >= w1_sum - eff_target_w1)
                model.add(dev_w1 >= eff_target_w1 - w1_sum)
                dev_w1_sq = model.new_int_var(0, 49, f"devw1_sq_d{d_idx}")
                model.add_multiplication_equality(dev_w1_sq, [dev_w1, dev_w1])
                _reg_abs_dev(dev_w1, dev_w1_sq, _w1_fn, eff_target_w1)

                dev_w2 = model.new_int_var(0, 7, f"devw2_d{d_idx}")
                model.add(dev_w2 >= w2_sum - eff_target_w2)
                model.add(dev_w2 >= eff_target_w2 - w2_sum)
                dev_w2_sq = model.new_int_var(0, 49, f"devw2_sq_d{d_idx}")
                model.add_multiplication_equality(dev_w2_sq, [dev_w2, dev_w2])
                _reg_abs_dev(dev_w2, dev_w2_sq, _w2_fn, eff_target_w2)

                if rank_mode_active:
                    rank_pos, n_shift = rank_pos_by_driver.get(drv.name, (1, 1))
                    rank_frac = (n_shift - rank_pos) / max(1, n_shift - 1)
                    sharp_mult = 2 if config.enforce_exact_weekly_targets else 1
                    w_2wk = min(
                        12_000,
                        max(4_500, int(config.weight_2wk_variance) * 4) * sharp_mult,
                    )
                    w_wk_split = (
                        12_000
                        if config.enforce_exact_weekly_targets
                        else min(
                            8_000,
                            max(2_200, int(config.weight_weekly_split_variance) * 8),
                        )
                    )

                    obj_terms.append(dev_2wk * (-w_2wk))
                    obj_terms.append(dev_2wk_sq * (-2_000 * sharp_mult))
                    obj_terms.append((dev_w1 + dev_w2) * (-w_wk_split))
                    obj_terms.append((dev_w1_sq + dev_w2_sq) * (-1_000))

                    rank_bonus = rank_shift_bonus_by_driver.get(drv.name, 0)
                    if rank_bonus > 0:
                        obj_terms.append(tot_sum * rank_bonus)

                    base_consec_w = (
                        min(800, max(300, int(config.weight_consecutive_days) * 8))
                        if drv.require_consecutive_days
                        else min(150, int(config.weight_consecutive_days))
                    )
                    consec_weight = (
                        max(1, round(base_consec_w * (0.75 + 0.75 * rank_frac)))
                        + (n_shift - rank_pos)
                        if base_consec_w > 0
                        else 0
                    )
                else:
                    rank_pos, n_shift = (1, 1)
                    rank_frac = 0.0
                    boost_mult = 2 if drv.priority_boost else 1
                    sharp_mult = 4 if config.enforce_exact_weekly_targets else 1

                    w_2wk = (
                        max(4_500, int(config.weight_2wk_variance) * 4)
                        * boost_mult
                        * sharp_mult
                    )
                    w_wk_split = (
                        250_000
                        if config.enforce_exact_weekly_targets
                        else max(2_200, int(config.weight_weekly_split_variance) * 8)
                        * boost_mult
                    )

                    obj_terms.append(dev_2wk * (-w_2wk))
                    obj_terms.append(dev_2wk_sq * (-3_500 * sharp_mult))
                    obj_terms.append((dev_w1 + dev_w2) * (-w_wk_split))
                    obj_terms.append((dev_w1_sq + dev_w2_sq) * (-1_500))

                    if drv.priority_boost:
                        obj_terms.append(
                            tot_sum * min(600, int(config.weight_priority_boost_bonus))
                        )
                    equity_gap = max(0, max_30d - int(drv.last_30_days_shifts))
                    if equity_gap > 0:
                        obj_terms.append(
                            tot_sum
                            * min(
                                500,
                                equity_gap
                                * max(10, int(config.weight_30d_equity_bonus) // 6),
                            )
                        )

                    consec_weight = (
                        min(800, max(300, int(config.weight_consecutive_days) * 8))
                        if drv.require_consecutive_days
                        else min(150, int(config.weight_consecutive_days))
                    )
                if consec_weight > 0:
                    for t in range(max(0, freeze_cutoff - 1), num_days - 1):
                        both_work = model.new_bool_var(f"adj_d{d_idx}_t{t}")
                        model.add_bool_and(
                            [work[(d_idx, t)], work[(d_idx, t + 1)]]
                        ).only_enforce_if(both_work)
                        model.add_bool_or(
                            [work[(d_idx, t)].Not(), work[(d_idx, t + 1)].Not()]
                        ).only_enforce_if(both_work.Not())
                        obj_terms.append(both_work * consec_weight)
                        _reg_adj(both_work, d_idx, t)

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

                raw_pref_weight = max(0, int(config.weight_preferred_vehicle))
                scaled_pref_top = (
                    max(1, raw_pref_weight // 16)
                    if raw_pref_weight >= 16
                    else raw_pref_weight
                )
                for v_idx, v_spec in enumerate(fleet):
                    v_id = v_spec.vehicle_id
                    c_size = veh_crew_sizes.get(v_id, 1)

                    pref_bonus = 0
                    if scaled_pref_top > 0 and v_id in active_pref_list:
                        rank_idx = active_pref_list.index(v_id)
                        if rank_mode_active:
                            choice_div = 1 if rank_idx == 0 else 4 * (rank_idx + 1)
                            base_pref = max(1, scaled_pref_top // choice_div)
                            pref_bonus = max(
                                1, round(base_pref * (0.5 + 2.0 * rank_frac))
                            ) + (n_shift - rank_pos)
                        else:
                            pref_bonus = max(1, scaled_pref_top // (rank_idx + 1))

                    qual_capacity_bonus = 0
                    if is_qual and any_two_person_active:
                        qual_capacity_bonus = 450 if c_size == 2 else -250

                    slot_weight = pref_bonus + qual_capacity_bonus
                    if slot_weight != 0:
                        for t in range(freeze_cutoff, num_days):
                            seats_for_vt = seats_by_veh_day[(v_idx, t)]
                            for s in shifts_tuple:
                                for seat in seats_for_vt:
                                    obj_terms.append(
                                        x[(d_idx, v_idx, t, s, seat)] * slot_weight
                                    )

                if config.preserve_existing_schedule and prev_result is not None:
                    w_day_keep = min(450, max(50, int(config.weight_day_work_change)))
                    w_veh_keep = min(
                        650, max(100, int(config.weight_unaffected_vehicle_change) // 2)
                    )
                    for t in range(freeze_cutoff, num_days):
                        prev_shf, prev_veh = prev_result.driver_lookup.get(
                            (drv.name, t), ("OFF", "—")
                        )
                        if is_worked_driver_lookup_entry(prev_shf, prev_veh):
                            obj_terms.append(work[(d_idx, t)] * w_day_keep)
                            for v_idx, v_spec in enumerate(fleet):
                                if (
                                    v_spec.vehicle_id == prev_veh
                                    and v_spec.is_active_on_day(t)
                                ):
                                    seats_for_vt = seats_by_veh_day[(v_idx, t)]
                                    for s in shifts_tuple:
                                        if s == normalize_raw_shift(prev_shf):
                                            for seat in seats_for_vt:
                                                obj_terms.append(
                                                    x[(d_idx, v_idx, t, s, seat)]
                                                    * w_veh_keep
                                                )
                        else:
                            obj_terms.append((1 - work[(d_idx, t)]) * (w_day_keep // 2))

            # 4. Optional Reference Tie-Breaker (`anchor_to_reference`)
            weight_ref = int(config.weight_reference_similarity)
            if anchor_to_reference and weight_ref > 0:
                driver_idx_map = {drv.name: idx for idx, drv in enumerate(drivers)}
                veh_idx_map = {
                    v_spec.vehicle_id: idx for idx, v_spec in enumerate(fleet)
                }
                for t, day_dict in CONTROL_PANEL_REFERENCE_MATRIX.items():
                    if freeze_cutoff <= t < num_days:
                        for s in shifts_tuple:
                            ref_list = day_dict.get(s, [])
                            for ref_pos, ref_vid in enumerate(ACTIVE_VEHICLES):
                                if ref_pos >= len(ref_list):
                                    continue
                                ref_v_idx = veh_idx_map.get(ref_vid)
                                if ref_v_idx is None or not fleet[
                                    ref_v_idx
                                ].is_active_on_day(t):
                                    continue
                                ref_driver = ref_list[ref_pos]
                                ref_d_idx = driver_idx_map.get(ref_driver)
                                if ref_d_idx is not None and not drv_fill_in.get(
                                    drivers[ref_d_idx].name, False
                                ):
                                    for seat in seats_by_veh_day[(ref_v_idx, t)]:
                                        if (ref_d_idx, ref_v_idx, t, s, seat) in x:
                                            obj_terms.append(
                                                x[(ref_d_idx, ref_v_idx, t, s, seat)]
                                                * weight_ref
                                            )

            s1_opt_flag: list[bool] = []
            if rank_mode_active:
                s3_ranked_hints: dict[cp_model.IntVar, int] = {}
                vf_total_cap = max(0.0, pass1_time_budget * 0.35)
                t_vf_start = time.perf_counter()

                def _vf_rem() -> float:
                    return max(
                        0.0,
                        min(
                            pass1_time_budget - (time.perf_counter() - t_pipe_start),
                            vf_total_cap - (time.perf_counter() - t_vf_start),
                        ),
                    )

                if unfilled and _vf_rem() > 0.01:
                    vf_s1 = _build_vehicle_free_core_model(
                        fleet=fleet,
                        drivers=drivers,
                        cycle_dates=cycle_dates,
                        config=config,
                        locked_state=locked_state,
                        veh_crew_sizes=veh_crew_sizes,
                        drv_qualified=drv_qualified,
                        drv_fill_in=drv_fill_in,
                        scaled_targets=scaled_targets,
                        rank_mode_active=rank_mode_active,
                        include_weekend_slack=False,
                    )
                    if vf_s1.unfilled_all and _vf_rem() > 0.01:
                        vf_s1.model.minimize(sum(vf_s1.unfilled_all))
                        vf_solver = cp_model.CpSolver()
                        vf_solver.parameters.max_time_in_seconds = min(
                            _vf_rem(),
                            0.40,
                            max(0.05, pipeline_time_budget * 0.12),
                        )
                        vf_solver.parameters.num_search_workers = 1
                        if self.random_seed is not None:
                            vf_solver.parameters.random_seed = int(self.random_seed)
                        elif effective_workers > 1:
                            vf_solver.parameters.random_seed = 42
                        if cp_model.CpSolver.Solve is _ORIG_CP_SOLVER_SOLVE:
                            vf_status = int(
                                vf_solver.Solve(
                                    vf_s1.model, _ZeroObjectiveStopCallback()
                                )
                            )
                        else:
                            vf_status = int(vf_solver.Solve(vf_s1.model))
                        if vf_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                            vf_best_u = round(vf_solver.ObjectiveValue())
                            vf_is_opt = (vf_status == cp_model.OPTIMAL) or (
                                vf_best_u == 0
                            )
                            if vf_is_opt and vf_best_u > 0:
                                model.add(sum(unfilled.values()) >= vf_best_u)
                            vf_s1.model.add(sum(vf_s1.unfilled_all) <= vf_best_u)
                            vf_slot_weights = _compute_driver_vehicle_slot_weights(
                                fleet=fleet,
                                drivers=drivers,
                                config=config,
                                freeze_cutoff=freeze_cutoff,
                                num_days=num_days,
                                veh_crew_sizes=veh_crew_sizes,
                                drv_qualified=drv_qualified,
                                drv_fill_in=drv_fill_in,
                                any_two_person_active=any_two_person_active,
                                rank_mode_active=rank_mode_active,
                                rank_pos_by_driver=rank_pos_by_driver,
                                prev_result=prev_result,
                                anchor_to_reference=anchor_to_reference,
                            )
                            vf_s3a_terms = _add_stage_3a_allocation_terms(
                                vf_s1,
                                drivers=drivers,
                                drv_fill_in=drv_fill_in,
                                locked_state=locked_state,
                                num_days=num_days,
                                config=config,
                                scaled_targets=scaled_targets,
                                snap_lookup=snap_lookup,
                                rank_mode_active=rank_mode_active,
                                rank_shift_bonus_by_driver=rank_shift_bonus_by_driver,
                            )
                            vf_w_day_keep = (
                                min(450, max(50, int(config.weight_day_work_change)))
                                if config.preserve_existing_schedule
                                and prev_result is not None
                                else 0
                            )
                            for d_idx, drv in enumerate(drivers):
                                if (
                                    drv.status.strip().lower() != "active"
                                    or drv_fill_in.get(drv.name, False)
                                ):
                                    continue
                                r_pos, n_shf = rank_pos_by_driver.get(drv.name, (1, 1))
                                r_frac = (n_shf - r_pos) / max(1, n_shf - 1)
                                vf_consec_cap = max(
                                    1,
                                    min(
                                        MAX_CONSECUTIVE_DAYS_LIMIT,
                                        int(
                                            drv.max_consecutive_days
                                            or MAX_CONSECUTIVE_DAYS_LIMIT
                                        ),
                                    ),
                                )
                                if (
                                    vf_consec_cap < MAX_CONSECUTIVE_DAYS_LIMIT
                                    and num_days >= vf_consec_cap + 1
                                ):
                                    for st_t in range(num_days - vf_consec_cap):
                                        if st_t + vf_consec_cap >= freeze_cutoff:
                                            vf_ex_c = vf_s1.model.new_bool_var(
                                                f"vf_ex_c_d{d_idx}_t{st_t}"
                                            )
                                            vf_s1.model.add(
                                                sum(
                                                    vf_s1.work[(d_idx, st_t + k)]
                                                    for k in range(vf_consec_cap + 1)
                                                )
                                                <= vf_consec_cap + vf_ex_c
                                            )
                                            vf_s3a_terms.append(vf_ex_c * (-4_500))
                                base_cw = (
                                    min(
                                        800,
                                        max(
                                            300,
                                            int(config.weight_consecutive_days) * 8,
                                        ),
                                    )
                                    if drv.require_consecutive_days
                                    else min(150, int(config.weight_consecutive_days))
                                )
                                cw = (
                                    max(1, round(base_cw * (0.75 + 0.75 * r_frac)))
                                    + (n_shf - r_pos)
                                    if base_cw > 0
                                    else 0
                                )
                                if cw > 0:
                                    for t in range(
                                        max(0, freeze_cutoff - 1), num_days - 1
                                    ):
                                        bw = vf_s1.model.new_bool_var(
                                            f"vf_adj_d{d_idx}_t{t}"
                                        )
                                        vf_s1.model.add_bool_and(
                                            [
                                                vf_s1.work[(d_idx, t)],
                                                vf_s1.work[(d_idx, t + 1)],
                                            ]
                                        ).only_enforce_if(bw)
                                        vf_s1.model.add_bool_or(
                                            [
                                                vf_s1.work[(d_idx, t)].Not(),
                                                vf_s1.work[(d_idx, t + 1)].Not(),
                                            ]
                                        ).only_enforce_if(bw.Not())
                                        vf_s3a_terms.append(bw * cw)
                                is_q_drv = drv_qualified.get(drv.name, False)
                                for t in range(freeze_cutoff, num_days):
                                    if vf_w_day_keep > 0 and prev_result is not None:
                                        p_shf, p_veh = prev_result.driver_lookup.get(
                                            (drv.name, t), ("OFF", "—")
                                        )
                                        if is_worked_driver_lookup_entry(p_shf, p_veh):
                                            vf_s3a_terms.append(
                                                vf_s1.work[(d_idx, t)] * vf_w_day_keep
                                            )
                                        else:
                                            vf_s3a_terms.append(
                                                (1 - vf_s1.work[(d_idx, t)])
                                                * (vf_w_day_keep // 2)
                                            )
                                    for s in shifts_tuple:
                                        ws_var = vf_s1.work_s.get((d_idx, t, s))
                                        if ws_var is None:
                                            continue
                                        best_sw = max(
                                            (
                                                vf_slot_weights.get(
                                                    (d_idx, v_idx, t, s), 0
                                                )
                                                for v_idx, v_sp in enumerate(fleet)
                                                if v_sp.is_active_on_day(t)
                                                and not (
                                                    veh_crew_sizes.get(
                                                        v_sp.vehicle_id, 1
                                                    )
                                                    == 2
                                                    and not is_q_drv
                                                )
                                            ),
                                            default=0,
                                        )
                                        if best_sw != 0:
                                            vf_s3a_terms.append(ws_var * best_sw)
                            seed_solver = vf_solver
                            if vf_s3a_terms and _vf_rem() > 0.01:
                                vf_s1.model.clear_hints()
                                vf_s1.model.maximize(sum(vf_s3a_terms))
                                vf_solver3 = cp_model.CpSolver()
                                vf_solver3.parameters.max_time_in_seconds = min(
                                    _vf_rem(),
                                    0.65,
                                    max(0.05, pipeline_time_budget * 0.14),
                                )
                                vf_solver3.parameters.num_search_workers = (
                                    effective_workers
                                )
                                if self.random_seed is not None:
                                    vf_solver3.parameters.random_seed = int(
                                        self.random_seed
                                    )
                                    if effective_workers > 1:
                                        vf_solver3.parameters.interleave_search = True
                                elif effective_workers > 1:
                                    vf_solver3.parameters.random_seed = 42
                                    vf_solver3.parameters.interleave_search = True
                                vf_st3 = int(vf_solver3.Solve(vf_s1.model))
                                if vf_st3 in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                                    seed_solver = vf_solver3
                            vf_work_s = {
                                k: int(seed_solver.Value(v))
                                for k, v in vf_s1.work_s.items()
                            }
                            rem_for_3c1 = _vf_rem()
                            if rem_for_3c1 >= 0.05:
                                _vf_3c1_st, vf_grid, _vf_x = (
                                    _solve_stage_3c1_vehicle_assignment(
                                        vf_work_s,
                                        fleet=fleet,
                                        drivers=drivers,
                                        cycle_dates=cycle_dates,
                                        freeze_cutoff=freeze_cutoff,
                                        locked_state=locked_state,
                                        prev_result=prev_result,
                                        seats_by_veh_day=seats_by_veh_day,
                                        veh_crew_sizes=veh_crew_sizes,
                                        drv_qualified=drv_qualified,
                                        slot_weights=vf_slot_weights,
                                        time_limit_seconds=min(
                                            rem_for_3c1,
                                            0.25,
                                            max(0.05, pipeline_time_budget * 0.09),
                                        ),
                                        num_search_workers=effective_workers,
                                        random_seed=self.random_seed,
                                    )
                                )
                            else:
                                vf_grid = _map_work_s_to_vehicles_deterministic(
                                    vf_work_s,
                                    fleet=fleet,
                                    drivers=drivers,
                                    cycle_dates=cycle_dates,
                                    freeze_cutoff=freeze_cutoff,
                                    locked_state=locked_state,
                                    prev_result=prev_result,
                                    seats_by_veh_day=seats_by_veh_day,
                                    veh_crew_sizes=veh_crew_sizes,
                                    drv_qualified=drv_qualified,
                                )
                            vf_w_map: dict[tuple[int, int], int] = {}
                            for d_idx, _drv in enumerate(drivers):
                                for t in range(num_days):
                                    w_val = int(
                                        seed_solver.Value(vf_s1.work[(d_idx, t)])
                                    )
                                    vf_w_map[(d_idx, t)] = w_val
                                    model.add_hint(work[(d_idx, t)], w_val)
                                    s3_ranked_hints[work[(d_idx, t)]] = w_val
                            for v_idx, v_spec in enumerate(fleet):
                                v_id = v_spec.vehicle_id
                                for t in range(num_days):
                                    for s in shifts_tuple:
                                        for seat in seats_by_veh_day[(v_idx, t)]:
                                            s_key = _shift_key_for_seat(s, seat)
                                            if t < freeze_cutoff:
                                                occ = (
                                                    locked_state.locked_slot_occupants.get(
                                                        (t, v_id, s_key)
                                                    )
                                                    or OPEN_SHIFT_LABEL
                                                )
                                            elif not v_spec.is_active_on_day(t):
                                                occ = "GROUNDED"
                                            else:
                                                occ = vf_grid.get(
                                                    (t, v_id, s_key), OPEN_SHIFT_LABEL
                                                )
                                            for d_idx, drv in enumerate(drivers):
                                                x_val = 1 if occ == drv.name else 0
                                                model.add_hint(
                                                    x[(d_idx, v_idx, t, s, seat)],
                                                    x_val,
                                                )
                                                s3_ranked_hints[
                                                    x[(d_idx, v_idx, t, s, seat)]
                                                ] = x_val
                                            if (v_idx, t, s, seat) in unfilled:
                                                u_val = (
                                                    1 if occ == OPEN_SHIFT_LABEL else 0
                                                )
                                                model.add_hint(
                                                    unfilled[(v_idx, t, s, seat)],
                                                    u_val,
                                                )
                                                s3_ranked_hints[
                                                    unfilled[(v_idx, t, s, seat)]
                                                ] = u_val
                            for avar, afn in aux_hint_fns:
                                aval = int(afn(vf_w_map))
                                model.add_hint(avar, aval)
                                s3_ranked_hints[avar] = aval

                hint_vars = [
                    *x.values(),
                    *work.values(),
                    *unfilled.values(),
                    *wknd_slack_vars,
                    *(avar for avar, _afn in aux_hint_fns),
                ]
                s3_ok_flag: list[bool] = []
                solve_status, cp_solver = _solve_rank_priority_lexicographic(
                    model,
                    unfilled_vars=list(unfilled.values()),
                    wknd_slack_vars=wknd_slack_vars,
                    lower_terms=obj_terms,
                    hint_vars=hint_vars,
                    total_time_budget=max(
                        0.05,
                        pass1_time_budget - (time.perf_counter() - t_pipe_start),
                    ),
                    effective_workers=effective_workers,
                    stage1_optimal_out=s1_opt_flag,
                    stage3_succeeded_out=s3_ok_flag,
                    stage3_hint_map=s3_ranked_hints if s3_ranked_hints else None,
                    random_seed=self.random_seed,
                )
                stage3_succeeded = bool(s3_ok_flag and s3_ok_flag[0])
            else:
                model.maximize(sum(obj_terms))
                cp_solver = cp_model.CpSolver()
                cp_solver.parameters.max_time_in_seconds = max(
                    0.05,
                    pass1_time_budget - (time.perf_counter() - t_pipe_start),
                )
                cp_solver.parameters.num_search_workers = effective_workers
                if self.random_seed is not None:
                    cp_solver.parameters.random_seed = int(self.random_seed)
                    if effective_workers > 1:
                        cp_solver.parameters.interleave_search = True
                solve_status = int(cp_solver.Solve(model))
                s1_opt_flag.append(solve_status == cp_model.OPTIMAL)
                stage3_succeeded = solve_status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
            stage1_proven_opt = bool(s1_opt_flag and s1_opt_flag[0])
            elapsed_p1 = time.perf_counter() - t_pipe_start

            if solve_status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                if solve_status == cp_model.INFEASIBLE:
                    honest_status = "INFEASIBLE"
                elif solve_status == cp_model.MODEL_INVALID:
                    honest_status = "MODEL_INVALID"
                elif solve_status == cp_model.UNKNOWN:
                    honest_status = "TIMEOUT"
                else:
                    honest_status = cp_solver.StatusName(solve_status) or "UNKNOWN"

                empty_grid: dict[tuple[int, str, str], str] = {}
                for day_idx, _, _, _ in day_labels:
                    for v_idx, v_spec in enumerate(fleet):
                        v_id = v_spec.vehicle_id
                        for s in shifts_tuple:
                            for seat in seats_by_veh_day[(v_idx, day_idx)]:
                                s_key = _shift_key_for_seat(s, seat)
                                empty_grid[(day_idx, v_id, s_key)] = (
                                    OPEN_SHIFT_LABEL
                                    if v_spec.is_active_on_day(day_idx)
                                    else "GROUNDED"
                                )
                empty_driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
                    (drv.name, day_idx): ("OFF", "—")
                    for drv in drivers
                    for day_idx in range(num_days)
                }
                return (
                    ScheduleResult(
                        status=honest_status,
                        objective_value=0.0,
                        solve_time_seconds=float(elapsed_p1),
                        fleet=fleet,
                        system_params=sys_params,
                        cycle_dates=cycle_dates,
                        driver_profiles=drivers,
                        assignments=[],
                        grid_lookup=empty_grid,
                        driver_lookup=empty_driver_lookup,
                        config=config,
                    ),
                    empty_grid,
                    stage1_proven_opt,
                    False,
                )

            raw_grid: dict[tuple[int, str, str], str] = {}
            for day_idx, _, _, _ in day_labels:
                is_locked_day = day_idx < freeze_cutoff
                for v_idx, v_spec in enumerate(fleet):
                    v_id = v_spec.vehicle_id
                    seats_for_vt = seats_by_veh_day[(v_idx, day_idx)]

                    for s in shifts_tuple:
                        for seat in seats_for_vt:
                            s_key = _shift_key_for_seat(s, seat)
                            if is_locked_day:
                                locked_drv = locked_state.locked_slot_occupants.get(
                                    (day_idx, v_id, s_key)
                                )
                                if locked_drv is not None:
                                    raw_grid[(day_idx, v_id, s_key)] = locked_drv
                                elif (
                                    prev_result is not None
                                    and (day_idx, v_id, s_key)
                                    in prev_result.grid_lookup
                                ):
                                    raw_grid[(day_idx, v_id, s_key)] = (
                                        prev_result.grid_lookup[(day_idx, v_id, s_key)]
                                    )
                                else:
                                    raw_grid[(day_idx, v_id, s_key)] = (
                                        OPEN_SHIFT_LABEL
                                        if v_spec.is_active_on_day(day_idx)
                                        else "GROUNDED"
                                    )
                                continue

                            if not v_spec.is_active_on_day(day_idx):
                                raw_grid[(day_idx, v_id, s_key)] = "GROUNDED"
                                continue

                            assigned_drv: str | None = None
                            for d_idx, drv in enumerate(drivers):
                                if (
                                    cp_solver.Value(x[(d_idx, v_idx, day_idx, s, seat)])
                                    == 1
                                ):
                                    assigned_drv = drv.name
                                    break

                            raw_grid[(day_idx, v_id, s_key)] = (
                                assigned_drv
                                if assigned_drv is not None
                                else OPEN_SHIFT_LABEL
                            )

            pass1_grid_snapshot = dict(raw_grid)
            remaining_p2 = pipeline_time_budget - (time.perf_counter() - t_pipe_start)
            (
                raw_grid,
                unfilled_count,
                pass2_status,
                pass2_skipped_budget,
                pass2_obj_delta,
            ) = _run_pass2_fill_in_on_grid(raw_grid, remaining_p2)
            final_objective = float(cp_solver.ObjectiveValue()) + pass2_obj_delta

            elapsed = time.perf_counter() - t_pipe_start
            locked_existing_lookup = (
                {
                    (drv_k, int(day_k)): val
                    for (drv_k, day_k), val in prev_result.driver_lookup.items()
                    if 0 <= int(day_k) < freeze_cutoff
                }
                if prev_result is not None and freeze_cutoff > 0
                else None
            )
            assignments, clean_grid, driver_lookup = (
                _rebuild_assignments_and_lookups_from_grid(
                    raw_grid,
                    fleet,
                    drivers,
                    cycle_dates,
                    existing_driver_lookup=locked_existing_lookup,
                )
            )
            all_optimal = (
                solve_status == cp_model.OPTIMAL
                and not pass2_skipped_budget
                and (pass2_status is None or pass2_status == cp_model.OPTIMAL)
            )
            status_str = "OPTIMAL" if all_optimal else "FEASIBLE"
            if freeze_cutoff > 0:
                status_str = f"{status_str} (Locked Days 0–{freeze_cutoff - 1})"
            if unfilled_count > 0:
                status_str = (
                    f"{status_str} ({unfilled_count} Open Seat"
                    f"{'s' if unfilled_count != 1 else ''})"
                )

            solved_out = ScheduleResult(
                status=status_str,
                objective_value=final_objective,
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
            solved_out.requirement_shortfall_notes = (
                compute_requirement_limited_shortfalls(
                    solved_out, locked_state=locked_state
                )
            )
            return (
                solved_out,
                pass1_grid_snapshot,
                stage1_proven_opt,
                stage3_succeeded,
            )

        # Feature-flag & kill-switch routing (`D-016`): disabled by default (100% legacy parity)
        if bool(config.enable_schedule_consistency):
            if (not is_schedule_consistency_env_enabled()) and not shadow_evaluation:
                logger.warning(
                    "Schedule consistency stage bypassed by SCHEDULE_CONSISTENCY_ENABLED gate "
                    "(unset or disabled); running unmodified existing solver."
                )
                base_res, _, base_s1_opt, _ = _solve_existing_pipeline(
                    total_time_budget
                )
                ks_diag = ConsistencySolveDiagnostics(
                    consistency_enabled=True,
                    kill_switched=True,
                    rank_mode_active=rank_mode_active,
                    baseline_status=str(base_res.status),
                    baseline_runtime_seconds=round(
                        float(base_res.solve_time_seconds), 4
                    ),
                    baseline_coverage_proven_optimal=base_s1_opt,
                    total_runtime_seconds=round(float(base_res.solve_time_seconds), 4),
                    fallback_triggered=False,
                    fallback_reason="kill_switched",
                    requirement_shortfall_notes=base_res.requirement_shortfall_notes,
                )
                self.last_consistency_diagnostics = ks_diag
                base_res.consistency_diagnostics = ks_diag
                return base_res

            ref_blocks: list[ScheduleResult] = list(
                getattr(self, "consistency_reference_blocks", []) or []
            )
            if not ref_blocks and preceding_block is not None:
                ref_blocks = [preceding_block]

            consistency_cfg = config
            if policy_disabled and bool(config.use_rank_priority_mode):
                consistency_cfg = deepcopy(config)
                consistency_cfg.use_rank_priority_mode = False

            res_consistent, diag = solve_hybrid_staged_consistency(
                fleet=fleet,
                drivers=drivers,
                sys_params=sys_params,
                cycle_dates=cycle_dates,
                config=consistency_cfg,
                prev_result=prev_result,
                locked_state=locked_state,
                seats_by_veh_day=seats_by_veh_day,
                veh_crew_sizes=veh_crew_sizes,
                drv_qualified=drv_qualified,
                drv_fill_in=drv_fill_in,
                any_two_person_active=any_two_person_active,
                raw_snapshots=None if policy_disabled else raw_snapshots,
                rank_pos_by_driver=rank_pos_by_driver,
                rank_shift_bonus_by_driver=rank_shift_bonus_by_driver,
                scaled_targets=scaled_targets,
                consistency_reference_blocks=ref_blocks,
                anchor_to_reference=anchor_to_reference,
                total_time_budget=total_time_budget,
                effective_workers=effective_workers,
                run_existing_baseline=_solve_existing_pipeline,
                run_pass2_fill_in=_run_pass2_fill_in_on_grid,
                precomputed_baseline_bundle=_precomputed_baseline_bundle,
                random_seed=self.random_seed,
            )
            res_consistent.config = config
            self.last_consistency_diagnostics = diag
            return res_consistent

        self.last_consistency_diagnostics = None
        effective_pipeline_budget = (
            max(0.1, min(total_time_budget, float(_pipeline_budget_override)))
            if _pipeline_budget_override is not None
            else total_time_budget
        )
        (
            existing_res,
            existing_p1_grid,
            existing_s1_opt,
            existing_s3_ok,
        ) = _solve_existing_pipeline(effective_pipeline_budget)
        self._last_existing_p1_grid = existing_p1_grid
        self._last_existing_stage1_optimal = existing_s1_opt
        self._last_existing_stage3_succeeded = existing_s3_ok
        return existing_res


def solve_schedule(
    drivers: Sequence[DriverProfileORM | DriverProfile] | None = None,
    fleet: Sequence[VehicleSpecORM | VehicleSpec] | None = None,
    system_params: SystemConstraintParamsORM | SystemConstraintParams | None = None,
    cycle_dates: CycleDateConfigORM | CycleDateConfig | None = None,
    config: SolverConfigORM | SolverConfig | None = None,
    previous_result: ScheduleResult | None = None,
    anchor_to_reference: bool = False,
    preceding_published_block: ScheduleResult | None = None,
    ranking_snapshots: Mapping[str, DriverRankingSnapshot] | None = None,
    consistency_reference_blocks: Sequence[ScheduleResult] | None = None,
    shadow_evaluation: bool = False,
    random_seed: int | None = None,
) -> ScheduleResult:
    """
    Pure, headless CP-SAT solver entrypoint decoupled from Streamlit UI state.
    Accepts domain dataclasses or SQLAlchemy ORM models and returns a `ScheduleResult`.
    """
    return FleetScheduleSolver(
        fleet=fleet if fleet is not None else get_default_fleet(),
        drivers=drivers if drivers is not None else get_default_drivers(),
        system_params=system_params
        if system_params is not None
        else SystemConstraintParams(),
        cycle_dates=cycle_dates if cycle_dates is not None else CycleDateConfig(),
        config=config if config is not None else SolverConfig(),
        previous_result=previous_result,
        preceding_published_block=preceding_published_block,
        ranking_snapshots=ranking_snapshots,
        consistency_reference_blocks=consistency_reference_blocks,
        random_seed=random_seed,
    ).solve(
        anchor_to_reference=anchor_to_reference,
        shadow_evaluation=shadow_evaluation,
    )


@dataclass(frozen=True, slots=True)
class ConsistencyShadowComparisonBundle:
    """Read-only isolated-memory comparison of Existing vs. Week-to-Week Consistency schedules."""

    baseline_result: ScheduleResult
    proposed_result: ScheduleResult
    metrics: ConsistencyComparisonMetrics
    diagnostics: ConsistencySolveDiagnostics | None


def run_consistency_shadow_comparison(
    *,
    fleet: Sequence[VehicleSpec],
    drivers: Sequence[DriverProfile],
    system_params: SystemConstraintParams,
    cycle_dates: CycleDateConfig,
    config: SolverConfig,
    previous_result: ScheduleResult | None = None,
    preceding_published_block: ScheduleResult | None = None,
    consistency_reference_blocks: Sequence[ScheduleResult] = (),
    ranking_snapshots: Mapping[str, DriverRankingSnapshot] | None = None,
    anchor_to_reference: bool = False,
    auth_context: AuthContext | None = None,
    random_seed: int | None = None,
) -> ConsistencyShadowComparisonBundle:
    """Manager-only read-only shadow comparison executing Existing vs. Proposed in isolated memory.

    Enforces `require_manager(auth_context)` before running either solve. Never writes to
    Primary Active, Draft, Stacked, Archive, or any persistent storage.
    """
    require_manager(auth_context)

    base_cfg = deepcopy(config)
    base_cfg.enable_schedule_consistency = False
    prop_cfg = deepcopy(config)
    prop_cfg.enable_schedule_consistency = True

    ref_list = list(consistency_reference_blocks)
    if not ref_list and preceding_published_block is not None:
        ref_list = [preceding_published_block]

    baseline_solver = FleetScheduleSolver(
        fleet=deepcopy(list(fleet)),
        drivers=deepcopy(list(drivers)),
        system_params=deepcopy(system_params),
        cycle_dates=deepcopy(cycle_dates),
        config=base_cfg,
        previous_result=previous_result,
        preceding_published_block=preceding_published_block,
        ranking_snapshots=ranking_snapshots,
        consistency_reference_blocks=ref_list,
        random_seed=random_seed,
    )
    shared_baseline_budget = compute_consistency_baseline_budget(
        max(1.0, float(config.time_limit_seconds))
    )
    baseline_res = baseline_solver.solve(
        anchor_to_reference=anchor_to_reference,
        _pipeline_budget_override=shared_baseline_budget,
    )
    pre_base_grid = getattr(baseline_solver, "_last_existing_p1_grid", None)
    pre_base_s1_opt = bool(
        getattr(baseline_solver, "_last_existing_stage1_optimal", False)
    )
    pre_base_s3_ok = bool(
        getattr(baseline_solver, "_last_existing_stage3_succeeded", True)
    )
    pre_base_bundle = (
        (baseline_res, dict(pre_base_grid), pre_base_s1_opt, pre_base_s3_ok)
        if pre_base_grid is not None
        else None
    )

    proposed_solver = FleetScheduleSolver(
        fleet=deepcopy(list(fleet)),
        drivers=deepcopy(list(drivers)),
        system_params=deepcopy(system_params),
        cycle_dates=deepcopy(cycle_dates),
        config=prop_cfg,
        previous_result=previous_result,
        preceding_published_block=preceding_published_block,
        ranking_snapshots=ranking_snapshots,
        consistency_reference_blocks=ref_list,
        random_seed=random_seed,
    )
    proposed_res = proposed_solver.solve(
        anchor_to_reference=anchor_to_reference,
        shadow_evaluation=True,
        _precomputed_baseline_bundle=pre_base_bundle,
    )

    locked_state = extract_locked_cycle_state(
        lock_source=previous_result,
        fleet=list(fleet),
        drivers=list(drivers),
        num_days=int(cycle_dates.cycle_length_days),
        freeze_before_day_idx=int(config.freeze_before_day_idx),
        preceding_block=preceding_published_block,
        cycle_dates=cycle_dates,
        reference_blocks=ref_list,
    )
    metrics = compute_consistency_comparison(
        baseline_res,
        proposed_res,
        reference_blocks=ref_list,
        ranking_snapshots=ranking_snapshots,
        locked_state=locked_state,
        diagnostics=proposed_solver.last_consistency_diagnostics,
    )
    return ConsistencyShadowComparisonBundle(
        baseline_result=baseline_res,
        proposed_result=proposed_res,
        metrics=metrics,
        diagnostics=proposed_solver.last_consistency_diagnostics,
    )
