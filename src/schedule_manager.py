"""Tier 2 Service Layer: Schedule Activation, Stacking, Excel Apply & Session Hydration."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, overload

import streamlit as st
from sqlalchemy import and_, delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from src.auth import (
    AuthContext,
    AuthorizationError,
    _get_manager_auth_config,
    get_current_auth_context,
    purge_manager_only_session_keys,
    purge_manager_performance_session_keys,
    require_manager,
)
from src.database import (
    ARCHIVE_SNAPSHOTS_META_ID,
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    CycleDateConfigORM,
    DatabaseConfigurationError,
    DriverProfileORM,
    SystemConstraintParamsORM,
    VehicleGroundedDayORM,
    VehicleSpecORM,
    get_db_session,
    init_db,
)
from src.default_data import (
    ALL_VEHICLES,
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.email_service import load_recent_email_dispatch_logs
from src.history_store import (
    apply_historical_priority_boosts,
    archive_current_schedule,
    load_persistent_app_state_sync,
    load_schedule_history,
    load_schedule_history_sync,
    run_async,
    save_persistent_app_state,
    save_persistent_app_state_sync,
)
from src.mid_cycle_freeze import find_immediately_preceding_published_block
from src.models import (
    DRIVER_EMAILS,
    SEAT_2_SUFFIX,
    AssignmentRecord,
    CycleDateConfig,
    DriverProfile,
    HistoricalCycleRecord,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _get_vehicle_crew_size,
    _is_driver_fill_in,
    _is_driver_two_person_qualified,
    _normalize_crew_size,
    _set_driver_fill_in_attr,
    _set_driver_qualified_attr,
    _set_vehicle_crew_size_attr,
    is_synthetic_slot_status,
    is_worked_driver_lookup_entry,
)
from src.ranking_engine import DriverRankingSnapshot
from src.ranking_store import (
    _execute_get_ranking_policy,
    compute_live_ranking_snapshots_db,
)
from src.schedule_block_windows import (
    extract_cycle_dates_from_raw_stacked_blocks,
    find_overlapping_block_windows,
    format_primary_overlap_error,
)
from src.schedule_consistency import (
    STATUS_CONSISTENCY_ABORTED,
    STATUS_RANKING_INCOMPLETE,
    STATUS_RANKING_INVALID,
    STATUS_RANKING_UNAVAILABLE,
    resolve_consistency_reference_blocks,
)
from src.serialization import (
    _deserialize_schedule_result,
    _rebuild_assignments_and_lookups_from_grid,
    _serialize_schedule_result,
)
from src.solver import FleetScheduleSolver
from src.state_persistence import (
    _load_extended_state_from_db,
    _upsert_email_settings_in_session,
    get_published_schedule_version_token,
)
from src.swap_routes import _execute_list_swaps, _load_roster_drivers_from_db

logger = logging.getLogger(__name__)


def _strip_smtp_passwords(raw_cfg: dict[str, Any]) -> dict[str, Any]:
    """Removes plaintext SMTP password fields before caching or persisting metadata."""
    return {
        str(k): v
        for k, v in raw_cfg.items()
        if str(k).strip().lower() not in ("password", "smtp_password")
    }


async def _load_json_meta_row_locked(
    session: AsyncSession,
    row_id: int,
) -> tuple[ActiveScheduleMetadataORM | None, dict[str, Any] | None]:
    """Loads and row-locks `ActiveScheduleMetadataORM(id=row_id)` via `SELECT ... FOR UPDATE`."""
    stmt = (
        select(ActiveScheduleMetadataORM)
        .where(ActiveScheduleMetadataORM.id == row_id)
        .with_for_update()
    )
    meta_orm = (await session.execute(stmt)).scalars().first()
    if meta_orm is None or not meta_orm.grid_lookup_serialized:
        return meta_orm, None
    raw_dict = dict(meta_orm.grid_lookup_serialized)
    if PAYLOAD_JSON_KEY in raw_dict:
        try:
            decoded = json.loads(raw_dict[PAYLOAD_JSON_KEY])
            return meta_orm, decoded if isinstance(decoded, dict) else None
        except (ValueError, TypeError) as exc:
            logger.warning(
                "Corrupt JSON payload in active_schedule_metadata id=%s: %s",
                row_id,
                exc,
            )
            return meta_orm, None
    return meta_orm, raw_dict


async def _save_json_meta_row_locked(
    session: AsyncSession,
    row_id: int,
    status_label: str,
    payload: dict[str, Any],
    *,
    existing_row: ActiveScheduleMetadataORM | None = None,
) -> None:
    """Persists a JSON payload into `ActiveScheduleMetadataORM(id=row_id)` with UTC timestamp."""
    encoded = {PAYLOAD_JSON_KEY: json.dumps(payload)}
    now_utc = datetime.now(UTC)
    target = existing_row
    if target is None:
        stmt = (
            select(ActiveScheduleMetadataORM)
            .where(ActiveScheduleMetadataORM.id == row_id)
            .with_for_update()
        )
        target = (await session.execute(stmt)).scalars().first()

    if target is not None:
        target.status = status_label[:120]
        target.objective_value = 0.0
        target.solve_time_seconds = 0.0
        target.grid_lookup_serialized = encoded
        target.driver_lookup_serialized = {}
        target.saved_at = now_utc
        flag_modified(target, "grid_lookup_serialized")
        flag_modified(target, "driver_lookup_serialized")
    else:
        session.add(
            ActiveScheduleMetadataORM(
                id=row_id,
                status=status_label[:120],
                objective_value=0.0,
                solve_time_seconds=0.0,
                grid_lookup_serialized=encoded,
                driver_lookup_serialized={},
                saved_at=now_utc,
            )
        )


def _clear_manager_only_session_state() -> None:
    """Purges manager-only datasets, performance/scorecard state, and legacy secret keys from non-manager sessions."""
    purge_manager_only_session_keys()
    purge_manager_performance_session_keys()


def _resolve_grounded_from_day_idx(
    new_status: str,
    old_vehicle: VehicleSpec,
    freeze_cutoff: int,
    prev_result: ScheduleResult | None,
) -> int | None:
    """
    Determines `grounded_from_day_idx` when updating a vehicle's status:
    - If Active -> None.
    - If Grounded and `freeze_cutoff > 0`, checks whether the vehicle was worked in `0 .. freeze_cutoff - 1`
      (across both Seat 1 and Seat 2); if so, sets `grounded_from_day_idx = freeze_cutoff` so past days
      stay locked and active.
    """
    if new_status.strip().lower() == "active":
        return None
    if freeze_cutoff > 0:
        if old_vehicle.is_active:
            return freeze_cutoff
        if old_vehicle.grounded_from_day_idx is not None:
            return old_vehicle.grounded_from_day_idx
        if prev_result is not None:
            had_prior_work = any(
                prev_result.grid_lookup.get((t, old_vehicle.vehicle_id, s), "GROUNDED")
                not in (
                    "GROUNDED",
                    "UNASSIGNED",
                    "UNASSIGNED (Click Solve)",
                    "OPEN (Unfilled)",
                    "—",
                )
                for t in range(freeze_cutoff)
                for s in (
                    "Morning",
                    f"Morning{SEAT_2_SUFFIX}",
                    "Afternoon",
                    f"Afternoon{SEAT_2_SUFFIX}",
                )
            )
            if had_prior_work:
                return freeze_cutoff
    return None


def _refresh_session_cache_from_db(
    *,
    auth_context: AuthContext | None = None,
    published_version_token: str | None = None,
    raise_on_primary_error: bool = False,
) -> None:
    """
    Reloads `st.session_state` read-cache directly from PostgreSQL.
    Short-circuits immediately when `not ctx.has_app_access` (zero DB queries for
    unauthenticated visitors). Strictly gates manager-only datasets (`draft_payload`,
    `archive_snapshots_map`, `custom_driver_emails`, `persisted_smtp_config`,
    `email_dispatch_log`, `history_records`) behind Dispatch Manager authentication.
    """
    # Never leave plaintext manager PINs in session state
    st.session_state.pop("manager_access_pin", None)

    ctx = auth_context if auth_context is not None else get_current_auth_context()
    if not ctx.has_app_access:
        _clear_manager_only_session_state()
        st.session_state.stacked_blocks_raw = []
        st.session_state.swap_requests = []
        st.session_state.pop("_published_schedule_sync_token", None)
        st.session_state.pop("_schedule_auto_refreshed_notice", None)
        st.session_state._hydrated_for_manager = False
        return

    is_manager = ctx.is_manager
    draft_data, stacked_list, archive_map, email_bundle = run_async(
        _load_extended_state_from_db(auth_context=ctx)
    )
    st.session_state.stacked_blocks_raw = stacked_list

    if is_manager:
        st.session_state.draft_payload = draft_data
        draft_saved_at_token = email_bundle.get("__draft_schedule_saved_at__")
        if (
            draft_data is not None
            and isinstance(draft_saved_at_token, str)
            and draft_saved_at_token.strip()
        ):
            st.session_state._draft_schedule_saved_at = draft_saved_at_token.strip()
        else:
            st.session_state.pop("_draft_schedule_saved_at", None)
        st.session_state.archive_snapshots_map = archive_map
        if isinstance(email_bundle.get("custom_driver_emails"), dict):
            st.session_state.custom_driver_emails = dict(
                email_bundle["custom_driver_emails"]
            )
        elif "custom_driver_emails" not in st.session_state:
            st.session_state.custom_driver_emails = dict(DRIVER_EMAILS)
        if isinstance(email_bundle.get("smtp_config"), dict):
            st.session_state.persisted_smtp_config = _strip_smtp_passwords(
                email_bundle["smtp_config"]
            )
        try:
            st.session_state.email_dispatch_log = run_async(
                load_recent_email_dispatch_logs(limit=40, auth_context=ctx)
            )
        except (
            SQLAlchemyError,
            DatabaseConfigurationError,
            OSError,
            TimeoutError,
            RuntimeError,
        ) as exc:
            logger.warning(
                "Failed to hydrate email dispatch logs from EmailDispatchLogORM: %s",
                exc,
            )
            if "email_dispatch_log" not in st.session_state:
                st.session_state.email_dispatch_log = []
    else:
        _clear_manager_only_session_state()

    if isinstance(email_bundle.get("vehicle_crew_sizes"), dict):
        st.session_state.vehicle_crew_sizes = {
            str(k): _normalize_crew_size(v)
            for k, v in email_bundle["vehicle_crew_sizes"].items()
        }
    elif "vehicle_crew_sizes" not in st.session_state:
        st.session_state.vehicle_crew_sizes = {v_id: 1 for v_id in ALL_VEHICLES}

    if isinstance(email_bundle.get("driver_two_person_qualified"), dict):
        st.session_state.driver_two_person_qualified = {
            str(k): bool(v)
            for k, v in email_bundle["driver_two_person_qualified"].items()
        }
    elif "driver_two_person_qualified" not in st.session_state:
        st.session_state.driver_two_person_qualified = {}

    if isinstance(email_bundle.get("driver_fill_in"), dict):
        st.session_state.driver_fill_in = {
            str(k): bool(v) for k, v in email_bundle["driver_fill_in"].items()
        }
    elif "driver_fill_in" not in st.session_state:
        st.session_state.driver_fill_in = {}

    primary_load_failed = False
    try:
        loaded = load_persistent_app_state_sync(auth_context=ctx)
    except AuthorizationError:
        raise
    except (
        SQLAlchemyError,
        DatabaseConfigurationError,
        OSError,
        TimeoutError,
        RuntimeError,
    ) as exc:
        logger.error(
            "Failed to reload persistent app state in _refresh_session_cache_from_db: %s",
            exc,
        )
        if raise_on_primary_error:
            raise
        primary_load_failed = True
        loaded = None
    if loaded is not None:
        fleet, drivers, sys_params, cyc_dates, cfg, sched_res = loaded
        c_map = st.session_state.get("vehicle_crew_sizes", {})
        q_map = st.session_state.get("driver_two_person_qualified", {})
        f_map = st.session_state.get("driver_fill_in", {})

        raw_p_grid = email_bundle.get("__primary_grid_serialized__")
        merged_grid = dict(sched_res.grid_lookup)
        if isinstance(raw_p_grid, dict):
            for k_str, val in raw_p_grid.items():
                parts = str(k_str).split("|")
                if len(parts) == 3 and parts[0].strip().lstrip("-").isdigit():
                    t_i, v_i, s_i = int(parts[0]), parts[1], parts[2]
                    merged_grid[(t_i, v_i, s_i)] = str(val)
                    if s_i.endswith(SEAT_2_SUFFIX) and c_map.get(v_i, 1) < 2:
                        c_map[v_i] = 2

        for v_spec in fleet:
            _set_vehicle_crew_size_attr(v_spec, c_map.get(v_spec.vehicle_id, 1))
        for v_spec in sched_res.fleet:
            _set_vehicle_crew_size_attr(v_spec, c_map.get(v_spec.vehicle_id, 1))
        for d_prof in drivers:
            _set_driver_qualified_attr(d_prof, q_map.get(d_prof.name, False))
            _set_driver_fill_in_attr(
                d_prof, _is_driver_fill_in(d_prof.name, fill_in_map_override=f_map)
            )
        for d_prof in sched_res.driver_profiles:
            _set_driver_qualified_attr(d_prof, q_map.get(d_prof.name, False))
            _set_driver_fill_in_attr(
                d_prof, _is_driver_fill_in(d_prof.name, fill_in_map_override=f_map)
            )

        assignments, clean_grid, driver_lookup = (
            _rebuild_assignments_and_lookups_from_grid(
                merged_grid,
                sched_res.fleet,
                sched_res.driver_profiles,
                cyc_dates,
                vehicle_crew_sizes=c_map,
                existing_driver_lookup=sched_res.driver_lookup,
            )
        )
        sched_res.assignments = assignments
        sched_res.grid_lookup = clean_grid
        sched_res.driver_lookup = driver_lookup

        if is_manager and "enable_schedule_consistency" in email_bundle:
            hydrated_consistency = bool(
                email_bundle.get("enable_schedule_consistency", False)
            )
            cfg.enable_schedule_consistency = hydrated_consistency
            sched_res.config.enable_schedule_consistency = hydrated_consistency

        st.session_state.fleet = fleet
        st.session_state.drivers = drivers
        st.session_state.system_params = sys_params
        st.session_state.cycle_dates = cyc_dates
        st.session_state.config = cfg
        st.session_state.schedule_result = sched_res

    if is_manager:
        st.session_state.history_records = load_schedule_history_sync(auth_context=ctx)
    else:
        st.session_state.history_records = []
    st.session_state.swap_requests = run_async(_execute_list_swaps(auth_context=ctx))
    if not primary_load_failed:
        resolved_token = (
            published_version_token
            if published_version_token is not None
            else email_bundle.get("__published_schedule_version_token__")
        )
        if isinstance(resolved_token, str) and resolved_token:
            st.session_state._published_schedule_sync_token = resolved_token
    st.session_state._hydrated_for_manager = is_manager


def _get_published_schedule_blocks() -> list[tuple[str, str, ScheduleResult, bool]]:
    """
    Returns all currently published 2-week schedule blocks visible to drivers, sorted chronologically:
    Each item is `(block_id_week_of, block_label, ScheduleResult, is_primary)`.
    """
    primary_res: ScheduleResult = st.session_state.schedule_result
    primary_id = primary_res.cycle_dates.week1_start.isoformat()
    primary_lbl = f"Cycle: {primary_res.cycle_dates.window_summary}"

    blocks_by_id: dict[str, tuple[str, str, ScheduleResult, bool]] = {
        primary_id: (primary_id, primary_lbl, primary_res, True)
    }

    for raw_b in st.session_state.get("stacked_blocks_raw", []):
        try:
            b_res = _deserialize_schedule_result(
                raw_b,
                fallback_fleet=st.session_state.fleet,
                fallback_drivers=st.session_state.drivers,
                driver_two_person_qualified=st.session_state.get(
                    "driver_two_person_qualified"
                ),
                driver_fill_in=st.session_state.get("driver_fill_in"),
                supplement_drivers=st.session_state.drivers,
            )
            b_id = b_res.cycle_dates.week1_start.isoformat()
            if b_id == primary_id:
                continue
            b_lbl = str(
                raw_b.get("block_label") or f"Cycle: {b_res.cycle_dates.window_summary}"
            )
            blocks_by_id[b_id] = (b_id, b_lbl, b_res, False)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            logger.warning("Skipping corrupt stacked schedule block payload: %s", exc)
            continue

    return sorted(blocks_by_id.values(), key=lambda x: x[2].cycle_dates.week1_start)


def _shift_schedule_result_to_start_date(
    res: ScheduleResult,
    new_week1_start: date,
) -> ScheduleResult:
    """Returns a copy of `res` with its 14-day window shifted to `new_week1_start`."""
    shifted = deepcopy(res)
    new_cd = CycleDateConfig(
        week1_start=new_week1_start,
        cycle_length_days=int(res.cycle_dates.cycle_length_days),
    )
    shifted.cycle_dates = new_cd
    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
        shifted.grid_lookup,
        shifted.fleet,
        shifted.driver_profiles,
        new_cd,
    )
    shifted.assignments = assignments
    shifted.grid_lookup = clean_grid
    shifted.driver_lookup = driver_lookup
    return shifted


def _raw_stacked_block_matches_week_of(
    raw_block: Mapping[str, Any],
    week_of: str,
) -> bool:
    """Returns True when a persisted raw stacked-block payload matches `week_of`."""
    raw_id = str(
        raw_block.get("block_id")
        or (raw_block.get("cycle_dates") or {}).get("week1_start", "")
    ).strip()
    if raw_id == week_of:
        return True
    parsed = extract_cycle_dates_from_raw_stacked_blocks([raw_block])
    return bool(parsed and parsed[0].week1_start.isoformat() == week_of)


def _format_stack_window_conflict(
    stack_cd: CycleDateConfig,
    primary_cd: CycleDateConfig,
    stacked_windows: Sequence[CycleDateConfig],
) -> str | None:
    """
    Returns an error message when stacking `stack_cd` overlaps `primary_cd` or partially
    overlaps any window in `stacked_windows` (re-stacking on an existing stacked block's
    exact `week1_start` is allowed via `allow_exact_start`), else `None`.
    """
    latest_end = max([primary_cd.week2_end, *(w.week2_end for w in stacked_windows)])
    next_free_start = latest_end + timedelta(days=1)
    guidance = (
        f"Pick a Cycle Start on or after **{next_free_start.strftime('%b %d, %Y')}** to stack a new "
        "2-week block, or use **⚡ Save & Re-Solve Primary Schedule** to change the live cycle."
    )

    if find_overlapping_block_windows(stack_cd, [primary_cd]):
        return (
            f"The selected window ({stack_cd.window_summary}) overlaps the live Primary Active "
            f"cycle ({primary_cd.window_summary}); stacking there would replace the live schedule. "
            f"{guidance}"
        )

    stacked_conflicts = find_overlapping_block_windows(
        stack_cd,
        stacked_windows,
        allow_exact_start=stack_cd.week1_start,
    )
    if stacked_conflicts:
        blk_cd = stacked_conflicts[0]
        return (
            f"The selected window ({stack_cd.window_summary}) partially overlaps the stacked "
            f"block {blk_cd.window_summary}. {guidance}"
        )
    return None


def _find_stack_window_conflict(
    stack_cd: CycleDateConfig,
    primary_cd: CycleDateConfig,
    published_blocks: Sequence[tuple[str, str, ScheduleResult, bool]],
) -> str | None:
    """
    Returns an error message when stacking `stack_cd` is unsafe, else `None`.

    Refuses any window that overlaps the live Primary Active cycle (preventing silent
    replacement of the live schedule without archiving or locked days) and any window
    that partially overlaps an existing stacked block. Re-stacking on an existing stacked
    block's exact `week1_start` is allowed and updates that block in place.
    """
    stacked_windows = [
        blk_res.cycle_dates
        for _, _, blk_res, is_primary in published_blocks
        if not is_primary
    ]
    return _format_stack_window_conflict(stack_cd, primary_cd, stacked_windows)


@dataclass(frozen=True)
class RankingLoadResult:
    """Typed outcome of loading live DB ranking policy & snapshots for a solve (`D-013c` / `F-09`)."""

    policy_enabled: bool | None
    snapshots: dict[str, DriverRankingSnapshot] | None = None
    error: str | None = None

    @property
    def is_deliberately_disabled(self) -> bool:
        return self.policy_enabled is False and self.error is None

    @property
    def is_unavailable_error(self) -> bool:
        return self.error is not None or self.policy_enabled is None


def _coerce_ranking_load_result(
    raw: Mapping[str, DriverRankingSnapshot] | RankingLoadResult | None,
) -> RankingLoadResult:
    """Normalizes both typed `RankingLoadResult` and legacy `Mapping | None` test doubles."""
    if isinstance(raw, RankingLoadResult):
        return raw
    if isinstance(raw, Mapping):
        return RankingLoadResult(policy_enabled=True, snapshots=dict(raw))
    return RankingLoadResult(policy_enabled=False, snapshots=None)


def _unpack_ranking_load_for_solver(
    config: SolverConfig,
    load_result: RankingLoadResult | None,
) -> tuple[dict[str, DriverRankingSnapshot] | None, bool, str | None]:
    """Returns `(ranking_snapshots, ranking_policy_disabled, ranking_load_error)` without mutating `config`."""
    if not bool(config.use_rank_priority_mode):
        return None, False, None
    if load_result is None or load_result.is_unavailable_error:
        err_msg = (
            load_result.error
            if (load_result is not None and load_result.error)
            else "Ranking policy or snapshots could not be loaded from database."
        )
        return None, False, err_msg
    if load_result.is_deliberately_disabled:
        return None, True, None
    return load_result.snapshots, False, None


@overload
async def _load_live_ranking_snapshots_for_solve_async(
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext,
    return_load_result: Literal[False] = False,
) -> dict[str, DriverRankingSnapshot] | None: ...


@overload
async def _load_live_ranking_snapshots_for_solve_async(
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext,
    return_load_result: Literal[True],
) -> RankingLoadResult: ...


async def _load_live_ranking_snapshots_for_solve_async(
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext,
    return_load_result: bool = False,
) -> dict[str, DriverRankingSnapshot] | None | RankingLoadResult:
    """Loads live DB ranking snapshots for a Manager solve, respecting `D-013c` `policy.enabled`."""
    await init_db()
    async with get_db_session() as session:
        policy = await _execute_get_ranking_policy(
            session, auth_context=auth_context, seed_if_missing=False
        )
        if not policy.enabled:
            if return_load_result:
                return RankingLoadResult(policy_enabled=False, snapshots=None)
            return None
        snaps = await compute_live_ranking_snapshots_db(
            session,
            drivers,
            auth_context=auth_context,
            policy_override=policy,
        )
        if return_load_result:
            return RankingLoadResult(policy_enabled=True, snapshots=snaps)
        return snaps


def build_next_block_schedule_for_stack(
    latest_res: ScheduleResult,
    next_start: date,
    *,
    fleet: Sequence[VehicleSpec] | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    system_params: SystemConstraintParams | None = None,
    config: SolverConfig | None = None,
    history_records: Sequence[HistoricalCycleRecord] | None = None,
    published_blocks: Sequence[tuple[str, str, ScheduleResult, bool]] | None = None,
    archive_snapshots_map: Mapping[str, Any] | None = None,
    consistency_reference_blocks: Sequence[ScheduleResult] | None = None,
    sync_30d_and_boosts: bool = True,
    solve_immediately: bool = True,
    ranking_snapshots: Mapping[str, DriverRankingSnapshot] | None = None,
    auth_context: AuthContext | None = None,
) -> ScheduleResult:
    """
    Shared non-UI helper that prepares (and optionally solves) the next consecutive 2-week
    schedule block using `FleetScheduleSolver` with cross-block fatigue continuity
    (`preceding_published_block`). Requires Dispatch Manager authorization.
    """
    ctx = require_manager(auth_context)

    src_fleet = list(fleet) if fleet is not None else list(st.session_state.fleet)
    src_drivers = (
        list(drivers) if drivers is not None else list(st.session_state.drivers)
    )
    src_sys_params = (
        deepcopy(system_params)
        if system_params is not None
        else deepcopy(st.session_state.system_params)
    )
    src_cfg = (
        deepcopy(config) if config is not None else deepcopy(st.session_state.config)
    )
    src_history = (
        list(history_records)
        if history_records is not None
        else list(st.session_state.get("history_records", []))
    )

    draft_cd = CycleDateConfig(week1_start=next_start, cycle_length_days=14)
    draft_fleet = [
        _set_vehicle_crew_size_attr(
            VehicleSpec(
                vehicle_id=v.vehicle_id,
                status=v.status,
                shifts_per_day=v.shifts_per_day,
                grounded_from_day_idx=None,
            ),
            _get_vehicle_crew_size(v),
        )
        for v in deepcopy(src_fleet)
    ]
    draft_drivers = [
        _set_driver_fill_in_attr(
            _set_driver_qualified_attr(deepcopy(d), _is_driver_two_person_qualified(d)),
            _is_driver_fill_in(d),
        )
        for d in src_drivers
    ]
    for d in draft_drivers:
        d.unavailable_days = []

    if sync_30d_and_boosts:
        shift_counts = {
            d.name: sum(
                1
                for t in range(latest_res.cycle_dates.cycle_length_days)
                if is_worked_driver_lookup_entry(
                    latest_res.driver_lookup.get((d.name, t), ("OFF", "—"))
                )
            )
            for d in draft_drivers
        }
        targets_map = {d.name: d.target_2wk for d in draft_drivers}
        synthetic_rec = HistoricalCycleRecord(
            record_id="temp-latest",
            cycle_label=f"Cycle: {latest_res.cycle_dates.window_summary}",
            saved_at=datetime.now(UTC).isoformat(),
            driver_shift_counts=shift_counts,
            driver_targets=targets_map,
            grid_lookup_serialized={},
            notes="",
        )
        all_hist = [synthetic_rec] + src_history
        draft_drivers = apply_historical_priority_boosts(
            draft_drivers,
            synthetic_rec,
            fair_share_benchmark=int(src_sys_params.fair_share_target_avg),
            boost_shift_bonus=1,
            all_records=all_hist,
        )

    src_cfg.freeze_before_day_idx = 0
    src_cfg.preserve_existing_schedule = False

    if not solve_immediately:
        return build_control_panel_baseline_result(
            draft_fleet,
            draft_drivers,
            src_sys_params,
            draft_cd,
            src_cfg,
        )

    preceding_block = (
        find_immediately_preceding_published_block(draft_cd, published_blocks)
        if published_blocks is not None
        else latest_res
    )
    if consistency_reference_blocks is not None:
        resolved_consistency_refs = list(consistency_reference_blocks)
    else:
        src_archives = (
            archive_snapshots_map
            if archive_snapshots_map is not None
            else st.session_state.get("archive_snapshots_map")
        )
        src_published_for_refs: Sequence[Any] = (
            published_blocks if published_blocks is not None else [latest_res]
        )
        resolved_consistency_refs = resolve_consistency_reference_blocks(
            draft_cd,
            src_published_for_refs,
            archive_snapshots_map=src_archives
            if isinstance(src_archives, Mapping)
            else None,
        )
        if not resolved_consistency_refs and preceding_block is not None:
            resolved_consistency_refs = [preceding_block]

    resolved_ranking_snapshots: dict[str, DriverRankingSnapshot] | None = None
    ranking_policy_disabled = False
    ranking_load_error: str | None = None
    if bool(src_cfg.use_rank_priority_mode):
        if ranking_snapshots is not None:
            resolved_ranking_snapshots = dict(ranking_snapshots)
        else:
            try:
                raw_rank_load = run_async(
                    _load_live_ranking_snapshots_for_solve_async(
                        draft_drivers,
                        auth_context=ctx,
                        return_load_result=True,
                    )
                )
                rank_load = _coerce_ranking_load_result(raw_rank_load)
            except (
                SQLAlchemyError,
                DatabaseConfigurationError,
                OSError,
                TimeoutError,
                RuntimeError,
                ValueError,
                TypeError,
                KeyError,
                ArithmeticError,
            ) as exc:
                logger.warning(
                    "Unable to load live DB ranking snapshots for stack solve: %s",
                    exc,
                )
                rank_load = RankingLoadResult(
                    policy_enabled=None, snapshots=None, error=str(exc)
                )
            (
                resolved_ranking_snapshots,
                ranking_policy_disabled,
                ranking_load_error,
            ) = _unpack_ranking_load_for_solver(src_cfg, rank_load)

    solver = FleetScheduleSolver(
        fleet=draft_fleet,
        drivers=draft_drivers,
        system_params=src_sys_params,
        cycle_dates=draft_cd,
        config=src_cfg,
        previous_result=None,
        preceding_published_block=preceding_block,
        ranking_snapshots=resolved_ranking_snapshots,
        consistency_reference_blocks=resolved_consistency_refs,
        ranking_policy_disabled=ranking_policy_disabled,
        ranking_load_error=ranking_load_error,
    )
    return solver.solve(anchor_to_reference=False)


def _is_summary_only_schedule_result(res: ScheduleResult) -> bool:
    """Returns True when `res` lacks a fleet snapshot (e.g., a summary-only historical archive)."""
    return (not res.fleet) or (
        "summary only" in str(res.status or "").lower()
        and not res.grid_lookup
        and not res.assignments
    )


def _reject_non_solution_schedule_status(status: str | None, *, action: str) -> None:
    """Rejects failed, aborted, empty, bare-DRAFT, or unsolved-baseline schedule statuses
    before stacking or activating as Primary Active, while allowing valid solved,
    Control-Panel-baseline OPTIMAL, imported, restored, cloned, and manual schedules.
    """
    clean = str(status or "").strip().upper()
    clean = re.sub(r"^DRAFT(?:\s*[—–\-:]\s*|\s+|$)", "", clean).strip()
    if not clean:
        raise ValueError(
            f"Cannot {action} an unverified or failed schedule solve ({status})."
        )
    inner = clean.lstrip("(").strip()
    unambiguous_fail_tokens = (
        "INFEASIBLE",
        "TIMEOUT",
        "MODEL_INVALID",
        "SUMMARY ONLY",
        STATUS_RANKING_UNAVAILABLE,
        STATUS_RANKING_INCOMPLETE,
        STATUS_RANKING_INVALID,
        STATUS_CONSISTENCY_ABORTED,
    )
    prefix_fail_tokens = ("UNKNOWN", "UNASSIGNED", "BASELINE")
    if (
        any(tok in clean for tok in unambiguous_fail_tokens)
        or any(
            clean.startswith(tok) or inner.startswith(tok) for tok in prefix_fail_tokens
        )
        or "CLICK SOLVE" in clean
    ):
        raise ValueError(
            f"Cannot {action} an unverified or failed schedule solve ({status})."
        )


def _add_or_update_stacked_schedule_block(
    new_block_res: ScheduleResult,
    block_label: str = "",
    notes: str = "",
    overwrite_same_date: bool = False,
    *,
    shift_on_date_collision: bool = False,
    driver_fill_in: Mapping[str, bool] | None = None,
    auth_context: AuthContext | None = None,
) -> ScheduleResult:
    """
    Stacks a 2-week `ScheduleResult` block on top of the current schedule so multiple
    2-week blocks are concurrently visible and available for driver swap requests.
    Preserves the block's original `week1_start` by default (updating any matching-date
    stacked block cleanly) unless `shift_on_date_collision=True` is explicitly opted in.
    Raises `ValueError` when the resulting window overlaps the live Primary Active cycle
    or partially overlaps an existing stacked block (`_find_stack_window_conflict`).
    When `driver_fill_in` is supplied, persists those Fill-In flags into `id=5` inside the
    same row-locked transaction in canonical ascending order (`id=3 -> id=5`) strictly after
    overlap validation and before `_refresh_session_cache_from_db`.
    Requires Dispatch Manager authorization.
    """
    ctx = require_manager(auth_context)
    if _is_summary_only_schedule_result(new_block_res):
        raise ValueError(
            "Cannot stack a summary-only archive or schedule without a fleet/grid snapshot."
        )
    _reject_non_solution_schedule_status(new_block_res.status, action="stack")

    primary_res: ScheduleResult = st.session_state.schedule_result
    published = _get_published_schedule_blocks()
    existing_starts = {b[2].cycle_dates.week1_start for b in published}
    latest_start = (
        max(existing_starts) if existing_starts else primary_res.cycle_dates.week1_start
    )

    target_block = deepcopy(new_block_res)
    if (
        shift_on_date_collision
        and (not overwrite_same_date)
        and (target_block.cycle_dates.week1_start in existing_starts)
    ):
        shift_days = max(1, int(target_block.cycle_dates.cycle_length_days))
        next_start = latest_start + timedelta(days=shift_days)
        target_block = _shift_schedule_result_to_start_date(target_block, next_start)

    conflict_msg = _find_stack_window_conflict(
        target_block.cycle_dates,
        primary_res.cycle_dates,
        published,
    )
    if conflict_msg is not None:
        raise ValueError(conflict_msg)

    new_id = target_block.cycle_dates.week1_start.isoformat()
    lbl = f"Cycle: {target_block.cycle_dates.window_summary}"
    if block_label.strip() and target_block.cycle_dates.window_summary in block_label:
        lbl = block_label.strip()

    serialized_new = _serialize_schedule_result(
        target_block, block_label=lbl, notes=notes
    )
    clean_fill_in_updates: dict[str, bool] | None = (
        {str(k): bool(v) for k, v in driver_fill_in.items()}
        if driver_fill_in is not None
        else None
    )

    async def _persist_stacked_block_locked() -> list[dict[str, Any]]:
        await init_db()
        async with get_db_session() as session:
            # Canonical ascending lock order (D-008):
            # SystemConstraintParamsORM(1) -> Meta(1) -> CycleDateConfigORM(1) -> Meta(3) -> Meta(5)
            await session.execute(
                select(SystemConstraintParamsORM)
                .where(SystemConstraintParamsORM.id == 1)
                .with_for_update()
            )
            await session.execute(
                select(ActiveScheduleMetadataORM)
                .where(ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID)
                .with_for_update()
            )
            cd_row = (
                (
                    await session.execute(
                        select(CycleDateConfigORM)
                        .where(CycleDateConfigORM.id == 1)
                        .with_for_update()
                    )
                )
                .scalars()
                .first()
            )
            meta_row, wrapper = await _load_json_meta_row_locked(
                session, STACKED_BLOCKS_META_ID
            )
            current_raw: list[dict[str, Any]] = (
                list(wrapper["blocks"])
                if isinstance(wrapper, dict) and isinstance(wrapper.get("blocks"), list)
                else []
            )

            # Re-verify against live DB Primary & Stacked windows inside the row lock
            # so stale-session concurrent stack races cannot slip through.
            live_primary_cd = (
                cd_row.to_domain() if cd_row is not None else primary_res.cycle_dates
            )
            live_stacked_windows = extract_cycle_dates_from_raw_stacked_blocks(
                current_raw
            )
            db_conflict_msg = _format_stack_window_conflict(
                target_block.cycle_dates,
                live_primary_cd,
                live_stacked_windows,
            )
            if db_conflict_msg is not None:
                raise ValueError(db_conflict_msg)

            replaced = False
            for idx, existing in enumerate(current_raw):
                if _raw_stacked_block_matches_week_of(existing, new_id):
                    current_raw[idx] = serialized_new
                    replaced = True
                    break
            if not replaced:
                current_raw.append(serialized_new)

            current_raw.sort(
                key=lambda b: str((b.get("cycle_dates") or {}).get("week1_start", ""))
            )
            await _save_json_meta_row_locked(
                session,
                STACKED_BLOCKS_META_ID,
                status_label=f"STACKED_BLOCKS ({len(current_raw)})",
                payload={"blocks": current_raw},
                existing_row=meta_row,
            )

            # Fill-In flags join the same tx after id=3 so the refresh below hydrates them
            if clean_fill_in_updates is not None:
                await _upsert_email_settings_in_session(
                    session,
                    fill_in_updates=clean_fill_in_updates,
                )

            await session.commit()
            return current_raw

    updated_raw = run_async(_persist_stacked_block_locked())
    st.session_state.stacked_blocks_raw = updated_raw
    _refresh_session_cache_from_db(auth_context=ctx)
    return target_block


def _remove_stacked_schedule_block(
    block_id_week_of: str,
    *,
    auth_context: AuthContext | None = None,
) -> None:
    """
    Removes a stacked 2-week schedule block from the published multi-block store.
    Requires Dispatch Manager authorization and locks `STACKED_BLOCKS_META_ID` (`id=3`).
    """
    ctx = require_manager(auth_context)

    async def _delete_stacked_block_locked() -> None:
        await init_db()
        async with get_db_session() as session:
            meta_row, wrapper = await _load_json_meta_row_locked(
                session, STACKED_BLOCKS_META_ID
            )
            existing_raw: list[dict[str, Any]] = (
                list(wrapper["blocks"])
                if isinstance(wrapper, dict) and isinstance(wrapper.get("blocks"), list)
                else []
            )
            remaining = [
                b
                for b in existing_raw
                if str(
                    b.get("block_id")
                    or (b.get("cycle_dates") or {}).get("week1_start", "")
                )
                != block_id_week_of
            ]
            await _save_json_meta_row_locked(
                session,
                STACKED_BLOCKS_META_ID,
                status_label=f"STACKED_BLOCKS ({len(remaining)})",
                payload={"blocks": remaining},
                existing_row=meta_row,
            )
            await session.commit()

    run_async(_delete_stacked_block_locked())
    _refresh_session_cache_from_db(auth_context=ctx)


def _reconcile_driver_profiles_with_active_roster(
    target_res: ScheduleResult,
    active_roster: Sequence[DriverProfile],
    preserve_active_roster_profiles: bool = False,
) -> list[DriverProfile]:
    """
    Reconciles `target_res.driver_profiles` against the authoritative `active_roster`:
    - Drops any former/removed drivers from `driver_profiles` so they are never scheduled
      into future shifts or resurrected into `driver_profiles`.
    - Retains any newly added active roster drivers.
    - When `preserve_active_roster_profiles=False`, keeps `target_res`'s per-driver overrides
      (e.g., draft targets/PTO/flags) for drivers who are still on the active roster.
    - Never alters `target_res.grid_lookup`, `assignments`, or `driver_lookup`.
    """
    if not active_roster:
        return list(target_res.driver_profiles)

    target_by_lower = {d.name.strip().lower(): d for d in target_res.driver_profiles}
    reconciled: list[DriverProfile] = []
    for d_active in active_roster:
        low = d_active.name.strip().lower()
        if (not preserve_active_roster_profiles) and low in target_by_lower:
            chosen = deepcopy(target_by_lower[low])
            _set_driver_qualified_attr(
                chosen,
                _is_driver_two_person_qualified(
                    target_by_lower[low], result=target_res
                ),
            )
            _set_driver_fill_in_attr(
                chosen,
                _is_driver_fill_in(target_by_lower[low], result=target_res),
            )
            reconciled.append(chosen)
        else:
            kept = deepcopy(d_active)
            _set_driver_qualified_attr(kept, _is_driver_two_person_qualified(d_active))
            _set_driver_fill_in_attr(kept, _is_driver_fill_in(d_active))
            reconciled.append(kept)
    return reconciled


def _activate_schedule_result_as_primary(
    target_res: ScheduleResult,
    archive_outgoing: bool = True,
    outgoing_label: str = "",
    outgoing_notes: str = "Auto-archived when activating a new primary schedule",
    remove_from_stacked_if_present: bool = True,
    preserve_active_roster_profiles: bool = False,
    *,
    auth_context: AuthContext | None = None,
) -> None:
    """
    Atomically sets `target_res` (from a Past Schedule, Draft Sandbox, or Stacked Block)
    as the live Primary Active Schedule in PostgreSQL inside a single row-locked transaction
    (zero duplicate assignment wipes), while reconciling active roster drivers so removed
    drivers are never resurrected and newly added drivers are never dropped.
    Requires Dispatch Manager authorization.
    """
    ctx = require_manager(auth_context)
    if _is_summary_only_schedule_result(target_res):
        raise ValueError(
            "Cannot activate a summary-only archive or schedule without a fleet/grid snapshot."
        )
    _reject_non_solution_schedule_status(target_res.status, action="activate")

    outgoing_res: ScheduleResult | None = st.session_state.get("schedule_result")
    active_roster_snapshot: list[DriverProfile] = list(
        st.session_state.get("drivers") or []
    )
    c_map_act = {
        v.vehicle_id: _get_vehicle_crew_size(v, result=target_res)
        for v in target_res.fleet
    }
    target_week_of = target_res.cycle_dates.week1_start.isoformat()

    async def _execute_atomic_activation() -> dict[str, dict[str, bool]]:
        await init_db()
        async with get_db_session() as session:
            # Canonical lock order (D-008):
            # SystemConstraintParamsORM(1) -> Meta(1) -> Meta(3) -> Meta(4) -> Meta(5)
            # Lock SystemConstraintParamsORM(1), Meta(1), and Meta(3) BEFORE reading
            # `driver_profiles` or mutating state so overlap rejections perform 0 DB writes
            # and stale sessions never resurrect removed drivers.
            await session.execute(
                select(SystemConstraintParamsORM)
                .where(SystemConstraintParamsORM.id == 1)
                .with_for_update()
            )
            await session.execute(
                select(ActiveScheduleMetadataORM)
                .where(ActiveScheduleMetadataORM.id == PRIMARY_ACTIVE_META_ID)
                .with_for_update()
            )
            stk_row, stk_wrapper = await _load_json_meta_row_locked(
                session, STACKED_BLOCKS_META_ID
            )
            existing_stacked: list[dict[str, Any]] = (
                list(stk_wrapper["blocks"])
                if isinstance(stk_wrapper, dict)
                and isinstance(stk_wrapper.get("blocks"), list)
                else []
            )
            live_stacked_windows = extract_cycle_dates_from_raw_stacked_blocks(
                existing_stacked
            )
            overlapping_stacked = find_overlapping_block_windows(
                target_res.cycle_dates,
                live_stacked_windows,
                allow_exact_start=(
                    target_res.cycle_dates.week1_start
                    if remove_from_stacked_if_present
                    else None
                ),
            )
            if overlapping_stacked:
                raise ValueError(
                    format_primary_overlap_error(
                        target_res.cycle_dates,
                        overlapping_stacked,
                        action_label="activate Primary schedule",
                    )
                )

            db_roster = await _load_roster_drivers_from_db(session)
            effective_active_roster = (
                db_roster if db_roster else list(active_roster_snapshot)
            )

            roster_to_persist = _reconcile_driver_profiles_with_active_roster(
                target_res,
                effective_active_roster,
                preserve_active_roster_profiles=preserve_active_roster_profiles,
            )
            sys_params_to_persist = deepcopy(target_res.system_params)
            sys_params_to_persist.total_driver_headcount = len(roster_to_persist)
            sys_params_to_persist.morning_drivers_headcount = sum(
                1 for d in roster_to_persist if d.shift_type == "Morning"
            )
            sys_params_to_persist.afternoon_drivers_headcount = sum(
                1 for d in roster_to_persist if d.shift_type == "Afternoon"
            )
            q_map_act_tx = {
                d.name: _is_driver_two_person_qualified(
                    d,
                    result=None if preserve_active_roster_profiles else target_res,
                )
                for d in roster_to_persist
            }
            f_map_act_tx = {
                d.name: _is_driver_fill_in(
                    d,
                    result=None if preserve_active_roster_profiles else target_res,
                )
                for d in roster_to_persist
            }

            # 1. Single-pass primary state persistence (SystemConstraintParams(1) & Meta(1) already locked)
            await save_persistent_app_state(
                fleet=target_res.fleet,
                drivers=roster_to_persist,
                system_params=sys_params_to_persist,
                cycle_dates=target_res.cycle_dates,
                config=target_res.config,
                schedule_result=target_res,
                session=session,
                auth_context=ctx,
                caller_holds_d008_locks=True,
            )

            # 2. Optionally prune activated block from stacked blocks under held row lock (`id=3`)
            if remove_from_stacked_if_present:
                remaining_stacked = [
                    b
                    for b in existing_stacked
                    if not _raw_stacked_block_matches_week_of(b, target_week_of)
                ]
                if len(remaining_stacked) != len(existing_stacked):
                    await _save_json_meta_row_locked(
                        session,
                        STACKED_BLOCKS_META_ID,
                        status_label=f"STACKED_BLOCKS ({len(remaining_stacked)})",
                        payload={"blocks": remaining_stacked},
                        existing_row=stk_row,
                    )

            # 3. Optionally archive outgoing primary schedule + snapshot under row lock (`id=4`)
            if archive_outgoing and outgoing_res is not None:
                lbl = (
                    outgoing_label.strip()
                    or f"Cycle: {outgoing_res.cycle_dates.window_summary}"
                )
                rec = await archive_current_schedule(
                    outgoing_res,
                    cycle_label=lbl,
                    notes=outgoing_notes,
                    overwrite_matching_label=True,
                    session=session,
                    auth_context=ctx,
                )
                arch_row, arch_wrapper = await _load_json_meta_row_locked(
                    session, ARCHIVE_SNAPSHOTS_META_ID
                )
                snaps = (
                    dict(arch_wrapper.get("snapshots", {}))
                    if isinstance(arch_wrapper, dict)
                    and isinstance(arch_wrapper.get("snapshots"), dict)
                    else {}
                )
                snaps[rec.record_id] = _serialize_schedule_result(
                    outgoing_res, block_label=lbl, notes=outgoing_notes
                )
                await _save_json_meta_row_locked(
                    session,
                    ARCHIVE_SNAPSHOTS_META_ID,
                    status_label=f"ARCHIVE_SNAPSHOTS ({len(snaps)})",
                    payload={"snapshots": snaps},
                    existing_row=arch_row,
                )

            # 4. Update crew-size and 2-person qualification metadata under row lock (`id=5`)
            email_row, email_wrapper = await _load_json_meta_row_locked(
                session, EMAIL_SETTINGS_META_ID
            )
            email_payload = (
                dict(email_wrapper) if isinstance(email_wrapper, dict) else {}
            )
            email_payload.pop("email_dispatch_log", None)
            if isinstance(email_payload.get("smtp_config"), dict):
                email_payload["smtp_config"] = _strip_smtp_passwords(
                    email_payload["smtp_config"]
                )
            email_payload["vehicle_crew_sizes"] = {
                str(k): _normalize_crew_size(v) for k, v in c_map_act.items()
            }
            email_payload["driver_two_person_qualified"] = {
                str(k): bool(v) for k, v in q_map_act_tx.items()
            }
            email_payload["driver_fill_in"] = {
                str(k): bool(v) for k, v in f_map_act_tx.items()
            }
            email_payload["enable_schedule_consistency"] = bool(
                target_res.config.enable_schedule_consistency
            )
            await _save_json_meta_row_locked(
                session,
                EMAIL_SETTINGS_META_ID,
                status_label="EMAIL_SETTINGS",
                payload=email_payload,
                existing_row=email_row,
            )

            await session.commit()
            return {
                "driver_two_person_qualified": q_map_act_tx,
                "driver_fill_in": f_map_act_tx,
            }

    act_maps = run_async(_execute_atomic_activation())
    st.session_state["vehicle_crew_sizes"] = c_map_act
    if isinstance(act_maps, dict):
        st.session_state["driver_two_person_qualified"] = dict(
            act_maps.get("driver_two_person_qualified", {})
        )
        st.session_state["driver_fill_in"] = dict(act_maps.get("driver_fill_in", {}))
    _refresh_session_cache_from_db(auth_context=ctx)


def _apply_imported_excel_schedule(
    imported_res: ScheduleResult,
    also_archive_and_sync_history: bool,
    archive_label: str,
    archive_notes: str,
    *,
    auth_context: AuthContext | None = None,
) -> None:
    """
    Executes row-locked SQL updates in PostgreSQL to apply an imported `.xlsx` schedule
    (call-outs, shift pickups, vehicle grounding, cycle dates, and driver targets).
    Requires Dispatch Manager authorization.
    """
    ctx = require_manager(auth_context)
    if _is_summary_only_schedule_result(imported_res):
        raise ValueError("Cannot apply a schedule without a fleet/grid snapshot.")

    existing_fill_in_snapshot = dict(st.session_state.get("driver_fill_in", {}))
    for v_spec in imported_res.fleet:
        _set_vehicle_crew_size_attr(
            v_spec, _get_vehicle_crew_size(v_spec, result=imported_res)
        )
    for d_prof in imported_res.driver_profiles:
        _set_driver_qualified_attr(
            d_prof, _is_driver_two_person_qualified(d_prof, result=imported_res)
        )
        _set_driver_fill_in_attr(
            d_prof,
            bool(d_prof.is_fill_in)
            or _is_driver_fill_in(
                d_prof.name, fill_in_map_override=existing_fill_in_snapshot
            ),
        )
    c_map_imp = {
        v.vehicle_id: _get_vehicle_crew_size(v, result=imported_res)
        for v in imported_res.fleet
    }
    q_map_imp = {
        d.name: _is_driver_two_person_qualified(d, result=imported_res)
        for d in imported_res.driver_profiles
    }
    f_map_imp = {
        d.name: _is_driver_fill_in(d, result=imported_res)
        for d in imported_res.driver_profiles
    }
    imp_assigns, imp_grid, imp_drv_lk = _rebuild_assignments_and_lookups_from_grid(
        imported_res.grid_lookup,
        imported_res.fleet,
        imported_res.driver_profiles,
        imported_res.cycle_dates,
        vehicle_crew_sizes=c_map_imp,
        existing_driver_lookup=imported_res.driver_lookup,
    )
    imported_res.assignments = imp_assigns
    imported_res.grid_lookup = imp_grid
    imported_res.driver_lookup = imp_drv_lk

    async def _execute_excel_import_sql() -> None:
        await init_db()
        now_utc = datetime.now(UTC)
        async with get_db_session() as session:
            # Canonical lock order (D-008):
            # SystemConstraintParamsORM(1) -> Meta(1) -> Meta(3) -> Meta(4) -> Meta(5)
            sp_orm = (
                (
                    await session.execute(
                        select(SystemConstraintParamsORM)
                        .where(SystemConstraintParamsORM.id == 1)
                        .with_for_update()
                    )
                )
                .scalars()
                .first()
            )
            primary_meta = (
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
            _, stk_wrapper = await _load_json_meta_row_locked(
                session, STACKED_BLOCKS_META_ID
            )
            existing_stacked: list[dict[str, Any]] = (
                list(stk_wrapper["blocks"])
                if isinstance(stk_wrapper, dict)
                and isinstance(stk_wrapper.get("blocks"), list)
                else []
            )
            live_stacked_windows = extract_cycle_dates_from_raw_stacked_blocks(
                existing_stacked
            )
            overlapping_stacked = find_overlapping_block_windows(
                imported_res.cycle_dates,
                live_stacked_windows,
            )
            if overlapping_stacked:
                raise ValueError(
                    format_primary_overlap_error(
                        imported_res.cycle_dates,
                        overlapping_stacked,
                        action_label="import Excel schedule as Primary",
                    )
                )

            cd_stmt = (
                select(CycleDateConfigORM)
                .where(CycleDateConfigORM.id == 1)
                .with_for_update()
            )
            cd_row = (await session.execute(cd_stmt)).scalars().first()
            if cd_row is not None:
                cd_row.week1_start = imported_res.cycle_dates.week1_start
                cd_row.cycle_length_days = int(
                    imported_res.cycle_dates.cycle_length_days
                )
                cd_row.updated_at = now_utc
            else:
                cd_new = CycleDateConfigORM.from_domain(
                    imported_res.cycle_dates, row_id=1
                )
                cd_new.updated_at = now_utc
                session.add(cd_new)

            # Upsert all imported vehicles under row locks so new vans satisfy FK constraints
            existing_v_rows = (
                (await session.execute(select(VehicleSpecORM).with_for_update()))
                .scalars()
                .all()
            )
            existing_v_by_id = {v.vehicle_id: v for v in existing_v_rows}
            for idx, v_spec in enumerate(imported_res.fleet):
                if v_spec.vehicle_id in existing_v_by_id:
                    v_orm = existing_v_by_id[v_spec.vehicle_id]
                    v_orm.status = v_spec.status
                    v_orm.shifts_per_day = int(v_spec.shifts_per_day)
                    v_orm.display_order = idx
                else:
                    new_v_orm = VehicleSpecORM.from_domain(v_spec, display_order=idx)
                    session.add(new_v_orm)
                    existing_v_by_id[v_spec.vehicle_id] = new_v_orm
            await session.flush()

            for v_spec in imported_res.fleet:
                if v_spec.grounded_from_day_idx is None:
                    await session.execute(
                        delete(VehicleGroundedDayORM).where(
                            VehicleGroundedDayORM.vehicle_id == v_spec.vehicle_id
                        )
                    )
                else:
                    g_stmt = (
                        select(VehicleGroundedDayORM)
                        .where(VehicleGroundedDayORM.vehicle_id == v_spec.vehicle_id)
                        .with_for_update()
                    )
                    g_existing = (await session.execute(g_stmt)).scalars().first()
                    if g_existing is not None:
                        g_existing.grounded_from_day_idx = int(
                            v_spec.grounded_from_day_idx
                        )
                    else:
                        session.add(
                            VehicleGroundedDayORM(
                                vehicle_id=v_spec.vehicle_id,
                                grounded_from_day_idx=int(v_spec.grounded_from_day_idx),
                            )
                        )
            await session.flush()

            all_persisted_vehicle_ids = set(existing_v_by_id.keys())
            drivers_to_persist = list(imported_res.driver_profiles)
            archived_rec = None
            if also_archive_and_sync_history:
                archived_rec = await archive_current_schedule(
                    imported_res,
                    cycle_label=archive_label,
                    notes=archive_notes,
                    overwrite_matching_label=True,
                    session=session,
                    auth_context=ctx,
                )
                all_recs = await load_schedule_history(
                    session=session, auth_context=ctx
                )
                fair_share_bench = (
                    int(sp_orm.fair_share_target_avg)
                    if sp_orm is not None
                    else int(imported_res.system_params.fair_share_target_avg)
                )
                drivers_to_persist = apply_historical_priority_boosts(
                    drivers_to_persist,
                    archived_rec,
                    fair_share_benchmark=fair_share_bench,
                    boost_shift_bonus=1,
                    all_records=all_recs,
                )

            # Upsert all imported drivers under row locks so new drivers satisfy FK constraints
            existing_d_rows = (
                (await session.execute(select(DriverProfileORM).with_for_update()))
                .scalars()
                .all()
            )
            existing_d_by_name = {d.name: d for d in existing_d_rows}
            next_order = len(existing_d_by_name)
            for d_prof in drivers_to_persist:
                clamped_min_wkly = max(0, int(d_prof.min_wkly))
                clamped_hard_min = max(
                    0, min(int(d_prof.hard_min_wkly), clamped_min_wkly)
                )
                if d_prof.name in existing_d_by_name:
                    d_orm = existing_d_by_name[d_prof.name]
                    d_orm.min_wkly = clamped_min_wkly
                    d_orm.hard_min_wkly = clamped_hard_min
                    d_orm.max_wkly = int(d_prof.max_wkly)
                    d_orm.target_2wk = int(d_prof.target_2wk)
                    d_orm.target_w1 = int(d_prof.target_w1)
                    d_orm.target_w2 = int(d_prof.target_w2)
                    d_orm.priority_boost = bool(d_prof.priority_boost)
                    d_orm.previous_cycle_shifts = int(d_prof.previous_cycle_shifts)
                    d_orm.last_30_days_shifts = int(d_prof.last_30_days_shifts)
                else:
                    new_d_orm = DriverProfileORM.from_domain(
                        d_prof,
                        roster_order=next_order,
                        valid_vehicle_ids=all_persisted_vehicle_ids,
                    )
                    new_d_orm.min_wkly = clamped_min_wkly
                    new_d_orm.hard_min_wkly = clamped_hard_min
                    next_order += 1
                    session.add(new_d_orm)
                    existing_d_by_name[d_prof.name] = new_d_orm
            await session.flush()

            existing_rows = (
                (await session.execute(select(AssignmentRecordORM).with_for_update()))
                .scalars()
                .all()
            )
            existing_by_slot: dict[tuple[int, str, str], AssignmentRecordORM] = {
                (int(r.day_idx), r.vehicle, r.shift): r for r in existing_rows
            }

            imported_by_slot: dict[tuple[int, str, str], AssignmentRecord] = {}
            for a_rec in imported_res.assignments:
                slot = (int(a_rec.day_idx), a_rec.vehicle, a_rec.shift)
                drv_clean = str(a_rec.driver or "").strip()
                if (
                    a_rec.vehicle in all_persisted_vehicle_ids
                    and drv_clean
                    and not is_synthetic_slot_status(drv_clean)
                    and slot not in imported_by_slot
                ):
                    imported_by_slot[slot] = a_rec

            for slot, old_orm in existing_by_slot.items():
                if slot not in imported_by_slot:
                    await session.delete(old_orm)

            for slot, a_rec in imported_by_slot.items():
                if slot in existing_by_slot:
                    await session.execute(
                        update(AssignmentRecordORM)
                        .where(
                            and_(
                                AssignmentRecordORM.day_idx == slot[0],
                                AssignmentRecordORM.vehicle == slot[1],
                                AssignmentRecordORM.shift == slot[2],
                            )
                        )
                        .values(
                            week_num=int(a_rec.week_num),
                            day_label=a_rec.day_label,
                            calendar_date=a_rec.calendar_date,
                            driver=a_rec.driver,
                        )
                    )
                else:
                    session.add(AssignmentRecordORM.from_domain(a_rec))

            grid_serialized = {
                f"{k[0]}|{k[1]}|{k[2]}": v for k, v in imported_res.grid_lookup.items()
            }
            driver_serialized = {
                f"{k[0]}|{k[1]}": [v[0], v[1]]
                for k, v in imported_res.driver_lookup.items()
            }
            if primary_meta is not None:
                primary_meta.status = imported_res.status
                primary_meta.objective_value = float(imported_res.objective_value)
                primary_meta.solve_time_seconds = float(imported_res.solve_time_seconds)
                primary_meta.grid_lookup_serialized = grid_serialized
                primary_meta.driver_lookup_serialized = driver_serialized
                primary_meta.saved_at = now_utc
                flag_modified(primary_meta, "grid_lookup_serialized")
                flag_modified(primary_meta, "driver_lookup_serialized")
            else:
                session.add(
                    ActiveScheduleMetadataORM(
                        id=PRIMARY_ACTIVE_META_ID,
                        status=imported_res.status,
                        objective_value=float(imported_res.objective_value),
                        solve_time_seconds=float(imported_res.solve_time_seconds),
                        grid_lookup_serialized=grid_serialized,
                        driver_lookup_serialized=driver_serialized,
                        saved_at=now_utc,
                    )
                )

            if also_archive_and_sync_history and archived_rec is not None:
                arch_row, wrapper = await _load_json_meta_row_locked(
                    session, ARCHIVE_SNAPSHOTS_META_ID
                )
                snaps = (
                    dict(wrapper.get("snapshots", {}))
                    if isinstance(wrapper, dict)
                    and isinstance(wrapper.get("snapshots"), dict)
                    else {}
                )
                snaps[archived_rec.record_id] = _serialize_schedule_result(
                    imported_res, block_label=archive_label, notes=archive_notes
                )
                await _save_json_meta_row_locked(
                    session,
                    ARCHIVE_SNAPSHOTS_META_ID,
                    status_label=f"ARCHIVE_SNAPSHOTS ({len(snaps)})",
                    payload={"snapshots": snaps},
                    existing_row=arch_row,
                )

            # Persist imported 2-crew & qualification metadata (`id=5`) last in canonical lock order
            email_row, email_wrapper = await _load_json_meta_row_locked(
                session, EMAIL_SETTINGS_META_ID
            )
            email_payload = (
                dict(email_wrapper) if isinstance(email_wrapper, dict) else {}
            )
            email_payload.pop("email_dispatch_log", None)
            if isinstance(email_payload.get("smtp_config"), dict):
                email_payload["smtp_config"] = _strip_smtp_passwords(
                    email_payload["smtp_config"]
                )
            merged_crew = dict(email_payload.get("vehicle_crew_sizes") or {})
            for v_id, c_val in c_map_imp.items():
                merged_crew[str(v_id)] = _normalize_crew_size(c_val)
            merged_qual = dict(email_payload.get("driver_two_person_qualified") or {})
            for d_name, q_val in q_map_imp.items():
                merged_qual[str(d_name)] = bool(q_val)
            merged_fill_in = dict(email_payload.get("driver_fill_in") or {})
            for d_name, f_val in f_map_imp.items():
                merged_fill_in[str(d_name)] = bool(f_val)
            email_payload["vehicle_crew_sizes"] = merged_crew
            email_payload["driver_two_person_qualified"] = merged_qual
            email_payload["driver_fill_in"] = merged_fill_in
            await _save_json_meta_row_locked(
                session,
                EMAIL_SETTINGS_META_ID,
                status_label="EMAIL_SETTINGS",
                payload=email_payload,
                existing_row=email_row,
            )

            await session.commit()

    run_async(_execute_excel_import_sql())
    st.session_state["vehicle_crew_sizes"] = {
        **dict(st.session_state.get("vehicle_crew_sizes", {})),
        **c_map_imp,
    }
    st.session_state["driver_two_person_qualified"] = {
        **dict(st.session_state.get("driver_two_person_qualified", {})),
        **q_map_imp,
    }
    st.session_state["driver_fill_in"] = {
        **dict(st.session_state.get("driver_fill_in", {})),
        **f_map_imp,
    }
    _refresh_session_cache_from_db(auth_context=ctx)


def _init_session_state(*, auth_context: AuthContext | None = None) -> None:
    """
    Bootstraps `st.session_state` on session start and handles Driver <-> Manager role
    transitions. Short-circuits before touching PostgreSQL when `not ctx.has_app_access`,
    never caches plaintext `manager_access_pin`, gates manager-only datasets behind manager
    auth, and re-hydrates or purges manager state whenever the role changes.
    """
    if "authenticated_manager_email" not in st.session_state:
        st.session_state.authenticated_manager_email = None
    # Purge any legacy plaintext PIN key from session_state
    st.session_state.pop("manager_access_pin", None)

    ctx = auth_context if auth_context is not None else get_current_auth_context()
    if not ctx.has_app_access:
        _clear_manager_only_session_state()
        st.session_state.pop("stacked_blocks_raw", None)
        st.session_state.pop("swap_requests", None)
        st.session_state.pop("_published_schedule_sync_token", None)
        st.session_state.pop("_schedule_auto_refreshed_notice", None)
        st.session_state._hydrated_for_manager = False
        st.session_state.initialized_from_disk = False
        return

    is_manager = ctx.is_manager
    if is_manager:
        resolved_emails, _ = _get_manager_auth_config()
        st.session_state.designated_manager_emails = list(resolved_emails)
    else:
        st.session_state.pop("designated_manager_emails", None)

    prev_hydrated_for_manager = bool(
        st.session_state.get("_hydrated_for_manager", False)
    )

    if not st.session_state.get("initialized_from_disk"):
        try:
            loaded = load_persistent_app_state_sync(auth_context=ctx)
        except (
            SQLAlchemyError,
            DatabaseConfigurationError,
            OSError,
            TimeoutError,
            RuntimeError,
        ) as exc:
            logger.error(
                "Database read/connection error during _init_session_state; "
                "skipping save_persistent_app_state_sync and using in-memory fallback: %s",
                exc,
            )
            default_fleet = get_default_fleet()
            default_drivers = get_default_drivers()
            default_sys_params = SystemConstraintParams()
            default_cyc_dates = CycleDateConfig()
            default_cfg = SolverConfig()
            default_sched_res = build_control_panel_baseline_result(
                default_fleet,
                default_drivers,
                default_sys_params,
                default_cyc_dates,
                default_cfg,
            )
            if "fleet" not in st.session_state:
                st.session_state.fleet = default_fleet
            if "drivers" not in st.session_state:
                st.session_state.drivers = default_drivers
            if "system_params" not in st.session_state:
                st.session_state.system_params = default_sys_params
            if "cycle_dates" not in st.session_state:
                st.session_state.cycle_dates = default_cyc_dates
            if "config" not in st.session_state:
                st.session_state.config = default_cfg
            if "schedule_result" not in st.session_state:
                st.session_state.schedule_result = default_sched_res
            if "stacked_blocks_raw" not in st.session_state:
                st.session_state.stacked_blocks_raw = []
            if "vehicle_crew_sizes" not in st.session_state:
                st.session_state.vehicle_crew_sizes = {v_id: 1 for v_id in ALL_VEHICLES}
            if "driver_two_person_qualified" not in st.session_state:
                st.session_state.driver_two_person_qualified = {}
            if "driver_fill_in" not in st.session_state:
                st.session_state.driver_fill_in = {}
            if "swap_requests" not in st.session_state:
                st.session_state.swap_requests = []
            if is_manager:
                if "draft_payload" not in st.session_state:
                    st.session_state.draft_payload = None
                if "archive_snapshots_map" not in st.session_state:
                    st.session_state.archive_snapshots_map = {}
                if "custom_driver_emails" not in st.session_state:
                    st.session_state.custom_driver_emails = dict(DRIVER_EMAILS)
                if "history_records" not in st.session_state:
                    st.session_state.history_records = []
            else:
                _clear_manager_only_session_state()
            st.session_state.db_read_error = True
            st.session_state.initialized_from_disk = False
            st.session_state._hydrated_for_manager = False
            return

        st.session_state.db_read_error = False
        if loaded is None:
            default_fleet = get_default_fleet()
            default_drivers = get_default_drivers()
            default_sys_params = SystemConstraintParams()
            default_cyc_dates = CycleDateConfig()
            default_cfg = SolverConfig()
            default_sched_res = build_control_panel_baseline_result(
                default_fleet,
                default_drivers,
                default_sys_params,
                default_cyc_dates,
                default_cfg,
            )
            if is_manager:
                save_persistent_app_state_sync(
                    default_fleet,
                    default_drivers,
                    default_sys_params,
                    default_cyc_dates,
                    default_cfg,
                    default_sched_res,
                    auth_context=ctx,
                )
            else:
                st.session_state.fleet = default_fleet
                st.session_state.drivers = default_drivers
                st.session_state.system_params = default_sys_params
                st.session_state.cycle_dates = default_cyc_dates
                st.session_state.config = default_cfg
                st.session_state.schedule_result = default_sched_res
        _refresh_session_cache_from_db(auth_context=ctx)
        st.session_state.initialized_from_disk = True
        st.session_state._hydrated_for_manager = is_manager
        return

    # Already initialized: handle Driver -> Manager unlock and Manager -> Driver lock transitions
    if is_manager and not prev_hydrated_for_manager:
        _refresh_session_cache_from_db(auth_context=ctx)
        st.session_state._hydrated_for_manager = True
    elif (not is_manager) and prev_hydrated_for_manager:
        _clear_manager_only_session_state()
        st.session_state.swap_requests = run_async(
            _execute_list_swaps(auth_context=ctx)
        )
        st.session_state._hydrated_for_manager = False
    elif not is_manager:
        # Lightweight published-schedule freshness check so Driver sessions see Manager updates
        # on their next interaction without crashing on transient DB errors.
        try:
            latest_token = run_async(
                get_published_schedule_version_token(auth_context=ctx)
            )
        except AuthorizationError:
            raise
        except (
            SQLAlchemyError,
            DatabaseConfigurationError,
            OSError,
            TimeoutError,
            RuntimeError,
        ) as exc:
            logger.warning(
                "Skipping Driver auto-refresh probe due to DB error: %s", exc
            )
            return

        cached_token = st.session_state.get("_published_schedule_sync_token")
        if latest_token is not None and latest_token != cached_token:
            try:
                _refresh_session_cache_from_db(
                    auth_context=ctx,
                    published_version_token=latest_token,
                    raise_on_primary_error=True,
                )
            except AuthorizationError:
                raise
            except (
                SQLAlchemyError,
                DatabaseConfigurationError,
                OSError,
                TimeoutError,
                RuntimeError,
            ) as exc:
                logger.warning("Driver auto-refresh failed due to DB error: %s", exc)
                return
            st.session_state._schedule_auto_refreshed_notice = (
                "🔄 Schedule updated automatically with the latest published changes."
            )
