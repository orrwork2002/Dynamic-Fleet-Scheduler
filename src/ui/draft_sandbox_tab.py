from __future__ import annotations

import html
import logging
import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import date, datetime, timedelta
from typing import Any, Literal, cast, overload
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from src.auth import (
    AuthContext,
    AuthorizationError,
    get_current_auth_context,
    require_manager,
)
from src.board_actions import (
    BoardConflictError,
    BoardEditValidationError,
    commit_draft_board_edits_db,
)
from src.database import DatabaseConfigurationError
from src.excel_exporter import _export_schedule_to_excel_crew_aware
from src.guardrails import _evaluate_driver_consecutive_streak
from src.history_store import run_async
from src.mid_cycle_freeze import (
    calendar_weekday_idx,
    compute_crew_aware_scaled_targets,
    extract_locked_cycle_state,
    find_immediately_preceding_published_block,
    resolve_authoritative_lock_source,
    resolve_fleet_grounding_for_mid_cycle,
    sync_locked_days_into_draft_grid,
)
from src.models import (
    MAX_CONSECUTIVE_DAYS_LIMIT,
    OPEN_SHIFT_LABEL,
    SEAT_2_SUFFIX,
    WEEKDAY_NAMES,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    VehicleSpec,
    _get_vehicle_crew_size,
    _is_called_out_cell,
    _is_driver_fill_in,
    _is_driver_two_person_qualified,
    _is_open_or_unassigned_cell,
    _normalize_crew_size,
    _set_driver_fill_in_attr,
    _set_driver_qualified_attr,
    is_schedule_consistency_env_enabled,
    is_synthetic_slot_status,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
)
from src.ranking_engine import DriverRankingSnapshot
from src.schedule_consistency import (
    STATUS_RANKING_UNAVAILABLE,
    ConsistencyComparisonMetrics,
    ConsistencySolveDiagnostics,
    is_solution_status,
    is_valid_historical_reference_schedule,
    resolve_consistency_reference_blocks,
)
from src.schedule_diff import (
    DriverScheduleComparison,
    ScheduleDiffReport,
    compute_driver_schedule_comparison,
    compute_schedule_diff,
)
from src.schedule_manager import (
    RankingLoadResult,
    _activate_schedule_result_as_primary,
    _add_or_update_stacked_schedule_block,
    _coerce_ranking_load_result,
    _get_published_schedule_blocks,
    _load_live_ranking_snapshots_for_solve_async,
    _reconcile_driver_profiles_with_active_roster,
    _refresh_session_cache_from_db,
    _unpack_ranking_load_for_solver,
    build_next_block_schedule_for_stack,
)
from src.serialization import (
    _deserialize_schedule_result,
    _rebuild_assignments_and_lookups_from_grid,
    _serialize_schedule_result,
)
from src.solver import (
    ConsistencyShadowComparisonBundle,
    FleetScheduleSolver,
    run_consistency_shadow_comparison,
)
from src.state_persistence import _save_draft_bundle_to_db
from src.ui.board_dialogs import board_flash_notice_key
from src.ui.components import (
    _render_published_blocks_manager_card,
)
from src.ui.individual_schedule import _render_individual_driver_schedule_view
from src.ui.interactive_board import InteractiveBoardSaveEvent
from src.ui.master_board import _render_master_schedule_section
from src.ui.rankings_tab import (
    _clamp_hard_min_wkly,
    _format_rank_preview,
    _ranking_rerun_cache_key,
)
from src.ui.sidebar import _compute_schedule_revision_token

logger = logging.getLogger(__name__)

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")
AUTO_GROUNDING_OPTION = "Auto (Freeze Cutoff)"
FULL_CYCLE_GROUNDING_OPTION = "Full Cycle (Day 0)"
DRAFT_PTO_STAGE_KEY = "draft_staged_pto_by_driver"
DRAFT_PTO_CONTEXT_KEY = "draft_staged_pto_context_token"
DRAFT_PTO_WIDGET_PREFIX = "draft_pto_days_multiselect_"


@st.cache_data(show_spinner=False, max_entries=16)
def _cached_export_draft_schedule_excel_bytes(
    revision_token: str,
    _res: ScheduleResult,
    _auth_context: AuthContext | None = None,
) -> bytes:
    _ = revision_token
    return _export_schedule_to_excel_crew_aware(_res, auth_context=_auth_context)


def _cached_export_draft_schedule_excel(
    revision_token: str,
    _res: ScheduleResult,
    *,
    auth_context: AuthContext | None = None,
) -> bytes:
    """Caches draft `.xlsx` export bytes keyed on the full schedule revision token."""
    ctx = require_manager(auth_context)
    return _cached_export_draft_schedule_excel_bytes(
        revision_token, _res, _auth_context=ctx
    )


cast(
    Any, _cached_export_draft_schedule_excel
).clear = _cached_export_draft_schedule_excel_bytes.clear


def _today_pacific() -> date:
    """Returns today's operational calendar date in America/Los_Angeles."""
    return datetime.now(PACIFIC_TZ).date()


def _infer_default_mid_cycle_cutoff(
    cycle_dates: CycleDateConfig,
    *,
    today: date | None = None,
) -> int:
    """Returns today's day index (1..cycle_len-1) if Pacific today falls inside `cycle_dates`, else 0."""
    ref_today = today if today is not None else _today_pacific()
    delta = (ref_today - cycle_dates.week1_start).days
    if 1 <= delta < int(cycle_dates.cycle_length_days):
        return int(delta)
    return 0


def _slugify_widget_token(value: str) -> str:
    """Converts a driver/vehicle/slot identifier into a safe deterministic widget key fragment."""
    return (
        re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")
        or "item"
    )


def _get_draft_pto_widget_key(cycle_start_iso: str, driver_name: str) -> str:
    """Returns a driver- and cycle-scoped Streamlit widget key for Draft PTO multiselect."""
    return f"draft_pto_days_multiselect_{_slugify_widget_token(cycle_start_iso)}_{_slugify_widget_token(driver_name)}"


def _get_single_slot_shift_key(cycle_start_iso: str, vehicle_id: str) -> str:
    """Returns a cycle- and vehicle-scoped widget key for the Single-Slot shift selector."""
    return f"draft_cell_shift_{_slugify_widget_token(cycle_start_iso)}_{_slugify_widget_token(vehicle_id)}"


def _get_single_slot_occupant_key(
    cycle_start_iso: str,
    day_idx: int,
    vehicle_id: str,
    shift_key: str,
) -> str:
    """Returns a slot-scoped widget key for the Single-Slot occupant selector."""
    return (
        f"draft_cell_new_occ_{_slugify_widget_token(cycle_start_iso)}_"
        f"d{int(day_idx)}_{_slugify_widget_token(vehicle_id)}_{_slugify_widget_token(shift_key)}"
    )


def _clear_draft_pto_widget_keys(session_state: Any) -> None:
    """Removes stale Draft PTO multiselect widget keys so defaults reload from DB/draft."""
    for key in [
        k
        for k in list(session_state.keys())
        if str(k).startswith(DRAFT_PTO_WIDGET_PREFIX)
    ]:
        session_state.pop(key, None)


def _clamp_weekly_shift_bounds(
    raw_min: int, raw_max: int, avail_days: int
) -> tuple[int, int]:
    """Clamps weekly shift bounds so `0 <= min_wkly <= max_wkly <= avail_days`."""
    safe_avail = max(0, int(avail_days))
    clamped_max = max(0, min(int(raw_max), safe_avail))
    clamped_min = max(0, min(int(raw_min), clamped_max))
    return clamped_min, clamped_max


def _sync_staged_draft_pto(
    session_state: Any,
    context_token: str,
    driver_profiles: Sequence[DriverProfile],
) -> dict[str, list[int]]:
    """
    Ensures the per-driver staged Draft PTO map in `session_state` is initialized for
    `context_token` (resetting only when a different draft snapshot is loaded).
    """
    if session_state.get(DRAFT_PTO_CONTEXT_KEY) != context_token or not isinstance(
        session_state.get(DRAFT_PTO_STAGE_KEY), dict
    ):
        _clear_draft_pto_widget_keys(session_state)
        staged = {
            d.name: sorted({int(day) for day in d.unavailable_days})
            for d in driver_profiles
        }
        session_state[DRAFT_PTO_STAGE_KEY] = staged
        session_state[DRAFT_PTO_CONTEXT_KEY] = context_token
        return staged

    staged = session_state[DRAFT_PTO_STAGE_KEY]
    for d in driver_profiles:
        if d.name not in staged:
            staged[d.name] = sorted({int(day) for day in d.unavailable_days})
    return staged


def _record_staged_draft_pto(
    session_state: Any,
    driver_name: str,
    selected_day_indices: Sequence[int],
) -> list[int]:
    """Stages a driver's unsaved PTO day indices so switching drivers preserves edits."""
    staged = session_state.get(DRAFT_PTO_STAGE_KEY)
    if not isinstance(staged, dict):
        staged = {}
        session_state[DRAFT_PTO_STAGE_KEY] = staged
    normalized = sorted({int(day) for day in selected_day_indices})
    staged[driver_name] = normalized
    return normalized


def _clear_staged_draft_pto(session_state: Any) -> None:
    """Clears staged Draft PTO edits and widget keys after saving, discarding, or replacing the draft."""
    session_state.pop(DRAFT_PTO_STAGE_KEY, None)
    session_state.pop(DRAFT_PTO_CONTEXT_KEY, None)
    _clear_draft_pto_widget_keys(session_state)


def _resolve_driver_unavailable_days_for_save(
    driver_name: str,
    fallback_days: Sequence[int],
    staged_pto_map: Mapping[str, Sequence[int]],
    valid_day_indices: set[int],
) -> list[int]:
    """Resolves a driver's PTO day indices on Save using staged edits across all modified drivers."""
    raw_days = staged_pto_map.get(driver_name, fallback_days)
    return sorted({int(day) for day in raw_days if int(day) in valid_day_indices})


def _build_grounding_day_options(cycle_dates: CycleDateConfig) -> list[str]:
    """Returns the Draft Fleet 'Grounded From Day' dropdown options including Full Cycle (Day 0)."""
    return [AUTO_GROUNDING_OPTION, FULL_CYCLE_GROUNDING_OPTION] + [
        f"Day {idx} ({lbl})" for idx, _, lbl, _ in cycle_dates.day_labels
    ]


def _default_grounding_day_label(
    vehicle: VehicleSpec,
    cycle_dates: CycleDateConfig,
    freeze_cutoff: int,
) -> str:
    """Computes the initial 'Grounded From Day' dropdown label for a vehicle row."""
    cycle_len = len(cycle_dates.day_labels)
    if vehicle.is_active:
        return AUTO_GROUNDING_OPTION
    if (
        vehicle.grounded_from_day_idx is not None
        and 0 <= int(vehicle.grounded_from_day_idx) < cycle_len
    ):
        g_idx = int(vehicle.grounded_from_day_idx)
        if g_idx == 0:
            return FULL_CYCLE_GROUNDING_OPTION
        return f"Day {g_idx} ({cycle_dates.day_labels[g_idx][2]})"
    if freeze_cutoff > 0 and cycle_len > 0:
        clamped = min(int(freeze_cutoff), cycle_len - 1)
        return f"Day {clamped} ({cycle_dates.day_labels[clamped][2]})"
    return FULL_CYCLE_GROUNDING_OPTION


@overload
def _load_ranking_snapshots_safe(
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext,
    db_degraded: bool,
    use_rerun_cache: bool = True,
    return_load_result: Literal[False] = False,
) -> dict[str, DriverRankingSnapshot] | None: ...


@overload
def _load_ranking_snapshots_safe(
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext,
    db_degraded: bool,
    use_rerun_cache: bool = True,
    return_load_result: Literal[True],
) -> RankingLoadResult: ...


def _load_ranking_snapshots_safe(
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext,
    db_degraded: bool,
    use_rerun_cache: bool = True,
    return_load_result: bool = False,
) -> dict[str, DriverRankingSnapshot] | RankingLoadResult | None:
    """Loads live ranking snapshots for Draft previews (graceful) or solves (`return_load_result=True`)."""
    if db_degraded:
        if return_load_result:
            return RankingLoadResult(
                policy_enabled=None,
                snapshots=None,
                error="Database is currently in degraded mode; ranking data unavailable.",
            )
        return None
    memo = (
        st.session_state.get("_ranking_rerun_memo")
        if (use_rerun_cache and not return_load_result)
        else None
    )
    cache_key = (
        _ranking_rerun_cache_key(drivers, auth_context)
        if isinstance(memo, dict)
        else None
    )
    if isinstance(memo, dict) and cache_key in memo:
        return memo[cache_key]
    try:
        if return_load_result:
            raw_res = run_async(
                _load_live_ranking_snapshots_for_solve_async(
                    drivers, auth_context=auth_context, return_load_result=True
                )
            )
            return _coerce_ranking_load_result(raw_res)
        result = run_async(
            _load_live_ranking_snapshots_for_solve_async(
                drivers, auth_context=auth_context
            )
        )
        if isinstance(memo, dict) and cache_key is not None:
            memo[cache_key] = result
        return result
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
        logger.warning("Ranking snapshots unavailable in Draft Sandbox: %s", exc)
        if return_load_result:
            return RankingLoadResult(
                policy_enabled=None, snapshots=None, error=str(exc)
            )
        return None


def _build_draft_driver_editor_column_config() -> dict[str, Any]:
    """Returns `st.data_editor` column configuration enforcing a Morning/Afternoon Shift dropdown."""
    return {
        "Shift": st.column_config.SelectboxColumn(
            "Shift",
            options=["Morning", "Afternoon"],
            required=True,
        ),
        "Fill-In 🔄": st.column_config.CheckboxColumn("Fill-In 🔄", default=False),
        "Last 30d Shifts": st.column_config.NumberColumn(
            "Last 30d Shifts", min_value=0, step=1
        ),
        "Min Wknd Off": st.column_config.NumberColumn(
            "Min Wknd Off", min_value=0, max_value=2, step=1
        ),
        "Hard Floor": st.column_config.NumberColumn(
            "Hard Floor",
            min_value=0,
            max_value=7,
            step=1,
            help="Minimum weekly shifts protected for this driver even in Tier 2 (clamped <= Min Wkly).",
        ),
        "Min Wkly": st.column_config.NumberColumn(
            "Min Wkly", min_value=0, max_value=7, step=1
        ),
        "Max Wkly": st.column_config.NumberColumn(
            "Max Wkly", min_value=0, max_value=7, step=1
        ),
        "2-Wk Target": st.column_config.NumberColumn(
            "2-Wk Target", min_value=0, max_value=14, step=1
        ),
        "W1 Target": st.column_config.NumberColumn(
            "W1 Target", min_value=0, max_value=7, step=1
        ),
        "W2 Target": st.column_config.NumberColumn(
            "W2 Target", min_value=0, max_value=7, step=1
        ),
    }


def _is_active_driver_grid_occupant(raw_val: str | None) -> bool:
    """Returns True when a grid cell value represents an assigned driver (not OPEN/GROUNDED/CALLED OUT)."""
    if not raw_val:
        return False
    cleaned = str(raw_val).strip()
    if not cleaned:
        return False
    return not (
        cleaned.upper() == "GROUNDED"
        or _is_open_or_unassigned_cell(cleaned)
        or _is_called_out_cell(cleaned)
        or is_synthetic_slot_status(cleaned)
    )


def _validate_draft_two_slot_swap(
    grid_lookup: Mapping[tuple[int, str, str], str],
    slot_a: tuple[int, str, str],
    slot_b: tuple[int, str, str],
) -> str | None:
    """
    Validates a Quick 2-Slot Swap inside Draft Sandbox.
    Blocks no-op same-slot swaps and cross-day swaps that would double-book a driver on the same day.
    Returns an error message string if invalid, or `None` when valid.
    """
    da, va, sa = slot_a
    db_idx, vb, sb = slot_b
    if (da, va, sa) == (db_idx, vb, sb):
        return "Select two different slots to swap."

    occ_a = str(grid_lookup.get((da, va, sa), OPEN_SHIFT_LABEL)).strip()
    occ_b = str(grid_lookup.get((db_idx, vb, sb), OPEN_SHIFT_LABEL)).strip()

    if da != db_idx:
        if _is_active_driver_grid_occupant(occ_a):
            norm_a = normalize_driver_name(occ_a).lower()
            for (t_k, v_k, s_k), val in grid_lookup.items():
                if (
                    int(t_k) == db_idx
                    and (v_k, s_k) != (vb, sb)
                    and _is_active_driver_grid_occupant(val)
                    and normalize_driver_name(str(val)).lower() == norm_a
                ):
                    return (
                        f"Cannot swap: {occ_a} is already scheduled on Day {db_idx} "
                        f"(Van {v_k}, {s_k}). Swapping would cause a same-day double-booking."
                    )
        if _is_active_driver_grid_occupant(occ_b):
            norm_b = normalize_driver_name(occ_b).lower()
            for (t_k, v_k, s_k), val in grid_lookup.items():
                if (
                    int(t_k) == da
                    and (v_k, s_k) != (va, sa)
                    and _is_active_driver_grid_occupant(val)
                    and normalize_driver_name(str(val)).lower() == norm_b
                ):
                    return (
                        f"Cannot swap: {occ_b} is already scheduled on Day {da} "
                        f"(Van {v_k}, {s_k}). Swapping would cause a same-day double-booking."
                    )
    return None


def _initialize_new_draft_result(
    mode: str,
    custom_start_date: date | None = None,
    sync_30d_and_boosts: bool = True,
    solve_immediately: bool = True,
    *,
    auth_context: AuthContext | None = None,
) -> tuple[ScheduleResult, str, str]:
    """
    Creates a new Draft `ScheduleResult`:
    - `mode == 'next_block'`: Sets `week1_start` to 14 days after the latest published block's `week1_start`,
      optionally syncs 30-day rolling counts and Priority Boosts from the current active schedule, and solves.
    - `mode == 'clone_active'`: Deep-copies the current Primary Active Schedule for private tinkering or mid-cycle re-solve.
    Requires Dispatch Manager authorization.
    """
    require_manager(auth_context)
    published = _get_published_schedule_blocks()
    latest_res = published[-1][2] if published else st.session_state.schedule_result
    primary_res: ScheduleResult = st.session_state.schedule_result

    if mode == "clone_active":
        cloned = deepcopy(primary_res)
        active_roster_now = list(st.session_state.get("drivers") or [])
        if active_roster_now:
            cloned.driver_profiles = _reconcile_driver_profiles_with_active_roster(
                cloned,
                active_roster_now,
                preserve_active_roster_profiles=False,
            )
            cloned.system_params.total_driver_headcount = len(cloned.driver_profiles)
            cloned.system_params.morning_drivers_headcount = sum(
                1 for d in cloned.driver_profiles if d.shift_type == "Morning"
            )
            cloned.system_params.afternoon_drivers_headcount = sum(
                1 for d in cloned.driver_profiles if d.shift_type == "Afternoon"
            )
        inferred_cutoff = int(
            cloned.config.freeze_before_day_idx
        ) or _infer_default_mid_cycle_cutoff(cloned.cycle_dates)
        cloned.config.freeze_before_day_idx = inferred_cutoff
        cloned.config.preserve_existing_schedule = True
        cloned.status = f"DRAFT (Cloned from {primary_res.cycle_dates.window_summary})"
        lbl = f"Draft: {cloned.cycle_dates.window_summary}"
        return (
            cloned,
            lbl,
            "Cloned from live active schedule for private fine-tuning / mid-cycle re-solve",
        )

    next_start = custom_start_date or (
        latest_res.cycle_dates.week1_start + timedelta(days=14)
    )
    draft_res = build_next_block_schedule_for_stack(
        latest_res,
        next_start,
        published_blocks=published,
        sync_30d_and_boosts=sync_30d_and_boosts,
        solve_immediately=solve_immediately,
        auth_context=auth_context,
    )
    if solve_immediately:
        if not is_solution_status(draft_res.status):
            raise ValueError(
                f"Draft solve did not produce a verified solution ({draft_res.status}); "
                "existing Draft Sandbox was preserved."
            )
        draft_res.status = f"DRAFT — {draft_res.status}"
    else:
        draft_res.status = "DRAFT (Baseline — Click Solve to Optimize)"

    lbl = f"Upcoming Cycle Draft: {draft_res.cycle_dates.window_summary}"
    return (
        draft_res,
        lbl,
        "Created in Draft Sandbox (Hidden from Drivers until Published)",
    )


def _build_diff_table_dataframe(
    report: ScheduleDiffReport,
    *,
    changed_only: bool = True,
) -> pd.DataFrame:
    """Builds a side-by-side slot comparison DataFrame from a `ScheduleDiffReport`."""
    rows = []
    source_slots = report.changed_slots if changed_only else report.slot_diffs
    for sd in source_slots:
        rows.append(
            {
                "Week": f"W{sd.week_num}",
                "Day": sd.day_label,
                "Date": sd.iso_date,
                "Vehicle": f"Van {sd.vehicle_id}",
                "Shift": sd.shift_key,
                "Previous / Published": sd.reference_value,
                "Draft": sd.draft_value,
                "Change": sd.kind.replace("_", " ").title(),
            }
        )
    return pd.DataFrame(rows)


def _build_driver_delta_dataframe(report: ScheduleDiffReport) -> pd.DataFrame:
    """Builds a per-driver shift-count delta DataFrame sorted by largest absolute delta."""
    ordered = sorted(
        report.driver_deltas,
        key=lambda d: (-abs(d.delta), d.driver_name.lower()),
    )
    return pd.DataFrame(
        [
            {
                "Driver": d.driver_name,
                "Shift Type": d.shift_type,
                "Previous Shifts": d.reference_shifts,
                "Draft Shifts": d.draft_shifts,
                "Delta": f"{d.delta:+d}" if d.delta != 0 else "0",
            }
            for d in ordered
        ]
    )


def _format_driver_day_slot(shift: str, vehicle: str) -> str:
    """Formats a driver's shift & vehicle pair for compact display in comparison tables/cards."""
    if shift.upper() == "OFF":
        return "OFF"
    if shift.upper().startswith("CALLED OUT"):
        return f"{shift} (Van {vehicle})" if vehicle and vehicle != "—" else shift
    return f"{shift} • Van {vehicle}" if vehicle and vehicle != "—" else shift


def _build_driver_comparison_dataframe(
    comparison: DriverScheduleComparison,
) -> pd.DataFrame:
    """Builds the color-codable 14-day side-by-side table for a single driver."""
    kind_labels = {
        "unchanged": "Unchanged",
        "added": "Added",
        "removed": "Removed",
        "changed_vehicle_or_shift": "Changed Van / Shift",
        "called_out": "Called Out",
    }
    return pd.DataFrame(
        [
            {
                "Week": f"W{day.week_num}",
                "Day": day.day_label,
                "Date": day.iso_date,
                "Previous / Published": _format_driver_day_slot(
                    day.reference_shift, day.reference_vehicle
                ),
                "Draft": _format_driver_day_slot(day.draft_shift, day.draft_vehicle),
                "Change": kind_labels.get(day.kind, day.kind.replace("_", " ").title()),
            }
            for day in comparison.days
        ]
    )


def _render_driver_comparison_legend_html() -> str:
    """Renders a compact inline color legend for individual driver comparison cards and tables."""
    items: tuple[tuple[str, str, str, str, str], ...] = (
        (
            "Worked (Same)",
            "1px solid #3b82f6",
            "rgba(59, 130, 246, 0.22)",
            "#dbeafe",
            "",
        ),
        (
            "OFF",
            "1px dashed rgba(148, 163, 184, 0.50)",
            "rgba(15, 23, 42, 0.45)",
            "#94a3b8",
            "",
        ),
        ("Added", "1px solid #10b981", "rgba(16, 185, 129, 0.20)", "#d1fae5", ""),
        (
            "Removed",
            "1px solid #f43f5e",
            "rgba(244, 63, 94, 0.20)",
            "#ffe4e6",
            "text-decoration:line-through;",
        ),
        ("Changed", "1px solid #f59e0b", "rgba(245, 158, 11, 0.20)", "#fef3c7", ""),
        ("Called Out", "1px solid #ef4444", "rgba(239, 68, 68, 0.24)", "#fecaca", ""),
    )
    chips = [
        (
            f"<span style='display:inline-flex; align-items:center; gap:0.3rem; "
            f"border:{border}; background:{bg}; color:{txt_color}; "
            "border-radius:999px; padding:0.15rem 0.55rem; font-size:0.72rem; "
            f"font-weight:600; {extra}'>{html.escape(label)}</span>"
        )
        for label, border, bg, txt_color, extra in items
    ]
    return (
        "<div style='display:flex; flex-wrap:wrap; align-items:center; gap:0.4rem; "
        "margin:0.35rem 0 0.55rem 0;'>"
        "<span style='font-size:0.72rem; color:#94a3b8; font-weight:600; margin-right:0.15rem;'>Legend:</span>"
        + "".join(chips)
        + "</div>"
    )


def _style_driver_comparison_row(row: pd.Series) -> list[str]:
    """Styles one row of the individual driver comparison DataFrame with Worked vs. OFF contrast and Removed strikethrough."""
    chg = str(row.get("Change", "")).strip().lower()
    col_names = list(row.index)
    if chg == "added":
        base = "background-color: rgba(16, 185, 129, 0.22); color: #d1fae5;"
        return [
            f"{base} border-left: 3px solid #10b981;" if i == 0 else base
            for i in range(len(col_names))
        ]
    if chg == "removed":
        base = "background-color: rgba(244, 63, 94, 0.20); color: #ffe4e6;"
        styles: list[str] = []
        for i, col in enumerate(col_names):
            cell_style = f"{base} border-left: 3px solid #f43f5e;" if i == 0 else base
            if str(col) == "Previous / Published":
                cell_style = f"{cell_style} text-decoration: line-through;"
            styles.append(cell_style)
        return styles
    if chg == "changed van / shift":
        base = "background-color: rgba(245, 158, 11, 0.20); color: #fef3c7;"
        return [
            f"{base} border-left: 3px solid #f59e0b;" if i == 0 else base
            for i in range(len(col_names))
        ]
    if chg == "called out":
        base = "background-color: rgba(239, 68, 68, 0.28); color: #fecaca;"
        return [
            f"{base} border-left: 3px solid #ef4444;" if i == 0 else base
            for i in range(len(col_names))
        ]

    draft_txt = str(row.get("Draft", "")).strip().upper()
    if draft_txt and draft_txt != "OFF" and not draft_txt.startswith("CALLED OUT"):
        base = "background-color: rgba(59, 130, 246, 0.22); color: #dbeafe;"
        return [
            f"{base} border-left: 3px solid #3b82f6;" if i == 0 else base
            for i in range(len(col_names))
        ]
    return [
        "background-color: rgba(15, 23, 42, 0.45); color: #94a3b8; "
        "border: 1px dashed rgba(148, 163, 184, 0.40);"
        for _ in col_names
    ]


def _render_driver_comparison_cards_html(
    comparison: DriverScheduleComparison,
    *,
    reference_label: str,
    draft_label: str,
) -> str:
    """
    Renders stacked 2-week visual calendar comparison cards (Previous / Published vs. Draft)
    for one driver, escaping all dynamic fields.
    """
    kind_styles: dict[str, tuple[str, str, str, str]] = {
        "worked_same": (
            "1px solid #3b82f6",
            "rgba(59, 130, 246, 0.18)",
            "Worked (Same)",
            "#93c5fd",
        ),
        "off": (
            "1px dashed rgba(148, 163, 184, 0.42)",
            "rgba(15, 23, 42, 0.45)",
            "OFF",
            "#94a3b8",
        ),
        "added": ("1px solid #10b981", "rgba(16, 185, 129, 0.16)", "Added", "#6ee7b7"),
        "removed": (
            "1px solid #f43f5e",
            "rgba(244, 63, 94, 0.16)",
            "Removed",
            "#fda4af",
        ),
        "changed_vehicle_or_shift": (
            "1px solid #f59e0b",
            "rgba(245, 158, 11, 0.16)",
            "Changed",
            "#fcd34d",
        ),
        "called_out": (
            "1px solid #ef4444",
            "rgba(239, 68, 68, 0.20)",
            "Called Out",
            "#fca5a5",
        ),
    }

    weeks: dict[int, list[Any]] = {}
    for day in comparison.days:
        weeks.setdefault(day.week_num, []).append(day)

    blocks_html: list[str] = [
        (
            "<div style='margin-top:0.5rem; margin-bottom:0.75rem;'>"
            f"<div style='font-size:0.85rem; color:#94a3b8; margin-bottom:0.25rem;'>"
            f"<strong>{html.escape(comparison.driver_name)}</strong> ({html.escape(comparison.shift_type)}) — "
            f"Previous/Published: <strong>{html.escape(reference_label)}</strong> vs. "
            f"Draft: <strong>{html.escape(draft_label)}</strong>"
            "</div>"
            f"{_render_driver_comparison_legend_html()}"
        )
    ]

    for wk_num in sorted(weeks.keys()):
        wk_days = weeks[wk_num]
        blocks_html.append(
            f"<div style='font-weight:700; font-size:0.88rem; color:#e2e8f0; margin:0.45rem 0 0.3rem 0;'>"
            f"Week {wk_num}</div>"
            "<div style='display:grid; grid-template-columns:repeat(7, minmax(115px, 1fr)); "
            "gap:0.45rem; overflow-x:auto; margin-bottom:0.5rem;'>"
        )
        for day in wk_days:
            if day.kind == "unchanged":
                draft_shift_up = str(day.draft_shift or "").strip().upper()
                visual_key = (
                    "worked_same"
                    if (
                        draft_shift_up
                        and draft_shift_up != "OFF"
                        and not draft_shift_up.startswith("CALLED OUT")
                    )
                    else "off"
                )
            else:
                visual_key = day.kind
            border_css, bg_c, badge_txt, badge_color = kind_styles.get(
                visual_key,
                (
                    "1px dashed rgba(148, 163, 184, 0.35)",
                    "rgba(30, 41, 59, 0.50)",
                    "Updated",
                    "#94a3b8",
                ),
            )
            prev_disp = html.escape(
                _format_driver_day_slot(day.reference_shift, day.reference_vehicle)
            )
            draft_disp = html.escape(
                _format_driver_day_slot(day.draft_shift, day.draft_vehicle)
            )
            if visual_key == "removed":
                prev_html = (
                    f"<span style='text-decoration:line-through; color:#fda4af;'>"
                    f"{prev_disp}</span>"
                )
            else:
                prev_html = prev_disp
            title_color = "#94a3b8" if visual_key == "off" else "#f8fafc"
            draft_color = "#94a3b8" if visual_key == "off" else "#f8fafc"
            blocks_html.append(
                f"<div style='border:{border_css}; background:{bg_c}; "
                "border-radius:8px; padding:0.45rem 0.5rem; font-size:0.78rem;'>"
                f"<div style='font-weight:700; color:{title_color};'>{html.escape(day.day_label)}</div>"
                f"<div style='font-size:0.70rem; color:{badge_color}; margin-bottom:0.3rem; font-weight:600;'>"
                f"{html.escape(day.iso_date)} • {html.escape(badge_txt)}</div>"
                "<div style='font-size:0.72rem; color:#cbd5e1;'>"
                f"<span style='color:#94a3b8;'>Prev:</span> {prev_html}</div>"
                f"<div style='font-size:0.74rem; font-weight:600; color:{draft_color}; margin-top:0.15rem;'>"
                f"<span style='color:#94a3b8; font-weight:400;'>Draft:</span> {draft_disp}</div>"
                "</div>"
            )
        blocks_html.append("</div>")

    blocks_html.append("</div>")
    return "".join(blocks_html)


def _render_draft_comparison_section(
    draft_res: ScheduleResult,
    reference_options: Sequence[tuple[str, ScheduleResult]],
    *,
    key_prefix: str = "draft_diff",
    is_manager: bool | None = None,
) -> ScheduleDiffReport | None:
    """
    Renders the Manager-only side-by-side Draft vs. Previous/Published schedule comparison view
    with highlighted changed slots, summary counts, and per-driver shift-count deltas.
    """
    auth_ctx = get_current_auth_context()
    if is_manager is False or not auth_ctx.is_manager:
        st.error(
            "🔒 Dispatch Manager authentication is required to view Draft schedule comparisons."
        )
        return None

    if not reference_options:
        st.info(
            "No Previous or Published reference schedule is available for comparison yet."
        )
        return None

    st.markdown(
        "##### 🔍 Side-by-Side Comparison: Draft vs. Previous / Published Schedule"
    )
    ref_labels = [lbl for lbl, _ in reference_options]
    ref_map = dict(reference_options)

    c_sel, c_chk = st.columns([1.8, 1.0])
    with c_sel:
        chosen_ref_lbl = st.selectbox(
            "Reference Schedule to Compare Against:",
            options=ref_labels,
            key=f"{key_prefix}_ref_select",
        )
    with c_chk:
        st.write("")
        changed_only = st.checkbox(
            "Show Changed Slots Only",
            value=True,
            key=f"{key_prefix}_changed_only",
        )

    ref_res = ref_map[str(chosen_ref_lbl)]
    report = compute_schedule_diff(draft_res, ref_res)
    summary = report.summary

    if not report.same_cycle_dates:
        st.caption(
            f"Comparing Draft (**{report.draft_window}**) against Reference (**{report.reference_window}**) aligned by Day Index (`Day 0`–`Day {int(draft_res.cycle_dates.cycle_length_days) - 1}`)."
        )

    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric("Changed Slots", summary.changed_count)
    m2.metric("Reassigned", summary.reassigned_count)
    m3.metric("Added", summary.added_count)
    m4.metric("Removed / Opened", summary.removed_count + summary.opened_count)
    m5.metric("Grounded", summary.grounded_count)
    m6.metric("Called Out", summary.called_out_count)

    left_diff, right_delta = st.columns([1.75, 1.0])
    with left_diff:
        st.markdown("###### 📋 Slot-by-Slot Changes (Previous / Published → Draft)")
        diff_df = _build_diff_table_dataframe(report, changed_only=bool(changed_only))
        if diff_df.empty:
            st.success(
                "✅ Draft matches the selected reference schedule on all compared slots."
            )
        else:

            def _style_diff_row(row: pd.Series) -> list[str]:
                chg = str(row.get("Change", "")).lower()
                if chg == "reassigned":
                    bg = "background-color: rgba(245, 158, 11, 0.20); color: #fef3c7;"
                elif chg == "added":
                    bg = "background-color: rgba(16, 185, 129, 0.22); color: #d1fae5;"
                elif chg in ("removed", "opened"):
                    bg = "background-color: rgba(244, 63, 94, 0.20); color: #ffe4e6;"
                elif chg == "grounded":
                    bg = "background-color: rgba(100, 116, 139, 0.28); color: #cbd5e1;"
                elif chg == "called out":
                    bg = "background-color: rgba(239, 68, 68, 0.28); color: #fecaca;"
                else:
                    bg = ""
                return [bg] * len(row)

            st.dataframe(
                diff_df.style.apply(_style_diff_row, axis=1),
                width="stretch",
                hide_index=True,
                height=520,
            )

    with right_delta:
        st.markdown("###### 👤 Per-Driver Shift-Count Deltas")
        delta_df = _build_driver_delta_dataframe(report)
        st.dataframe(
            delta_df,
            width="stretch",
            hide_index=True,
            height=520,
        )

    st.markdown(
        "###### 🔎 Individual Driver Side-by-Side Comparison (Previous / Published vs. Draft)"
    )
    driver_options = ["— Select a Driver to Compare —"] + [
        d.driver_name
        for d in sorted(report.driver_deltas, key=lambda x: x.driver_name.lower())
    ]
    selected_cmp_driver = st.selectbox(
        "Inspect Individual Driver Schedule Comparison:",
        options=driver_options,
        key=f"{key_prefix}_driver_compare_select",
    )
    if selected_cmp_driver and selected_cmp_driver != "— Select a Driver to Compare —":
        drv_cmp = compute_driver_schedule_comparison(
            str(selected_cmp_driver),
            draft_res,
            ref_res,
        )
        dc1, dc2, dc3, dc4 = st.columns(4)
        dc1.metric("Previous Shifts", drv_cmp.reference_shifts)
        dc2.metric("Draft Shifts", drv_cmp.draft_shifts)
        dc3.metric("Shift Delta", f"{drv_cmp.delta:+d}" if drv_cmp.delta != 0 else "0")
        dc4.metric("Changed Days", drv_cmp.changed_days_count)

        st.markdown(
            _render_driver_comparison_cards_html(
                drv_cmp,
                reference_label=str(chosen_ref_lbl),
                draft_label=f"Draft ({draft_res.cycle_dates.window_summary})",
            ),
            unsafe_allow_html=True,
        )

        drv_df = _build_driver_comparison_dataframe(drv_cmp)
        st.dataframe(
            drv_df.style.apply(_style_driver_comparison_row, axis=1),
            width="stretch",
            hide_index=True,
        )
    else:
        st.caption(
            "Choose a driver above to compare their 14-day Previous / Published schedule "
            "side-by-side with the Draft schedule."
        )

    return report


def _format_weekday_indices_short(weekdays: Sequence[int]) -> str:
    """Formats Sun=0..Sat=6 weekday indices as a compact comma-separated label."""
    if not weekdays:
        return "—"
    return ", ".join(WEEKDAY_NAMES[w] for w in weekdays if 0 <= int(w) <= 6)


def _render_consistency_shadow_comparison_section(
    *,
    draft_res: ScheduleResult,
    published_blocks: Sequence[tuple[str, str, ScheduleResult, bool]],
    lock_source_res: ScheduleResult | None,
    auth_context: AuthContext,
    db_degraded: bool,
) -> None:
    """Manager-only read-only shadow comparison panel (Existing vs. Week-to-Week Consistency).

    Runs strictly in isolated memory via `run_consistency_shadow_comparison` and NEVER
    persists, promotes, or publishes experimental schedules (`D-016`).
    """
    try:
        ctx = require_manager(auth_context)
    except AuthorizationError:
        return

    with st.expander(
        "🔬 Shadow Compare: Existing Solver vs. Week-to-Week Consistency (Read-Only Evaluation)",
        expanded=False,
    ):
        st.info(
            "Runs both the **Existing Production Scheduler** and the **Proposed Week-to-Week "
            "Consistency Scheduler** side-by-side in isolated memory using identical Draft inputs. "
            "**Read-only:** never writes to Primary Active, Draft, Stacked, or Archived schedules, "
            "and cannot publish experimental schedules."
        )
        draft_cd = draft_res.cycle_dates
        rev_token = (
            f"{_compute_schedule_revision_token(draft_res)}"
            f"|{float(draft_res.config.time_limit_seconds)}"
            f"|{bool(draft_res.config.preserve_existing_schedule)}"
            f"|{bool(draft_res.config.enforce_exact_weekly_targets)}"
            f"|{bool(draft_res.config.strict_shift_type)}"
        )
        shadow_refs = resolve_consistency_reference_blocks(
            draft_cd,
            published_blocks,
            archive_snapshots_map=st.session_state.get("archive_snapshots_map"),
        )
        if shadow_refs:
            ref_labels = ", ".join(r.cycle_dates.window_summary for r in shadow_refs)
            st.caption(f"**Historical Reference Cycles Loaded:** {ref_labels}")
        else:
            st.caption(
                "**Historical Reference Cycles Loaded:** None (evaluates intra-cycle W1↔W2 consistency)"
            )

        run_shadow = st.button(
            "🔬 Run Isolated Shadow Comparison",
            key="draft_consistency_run_shadow_btn",
            disabled=db_degraded,
        )
        if run_shadow:
            try:
                shadow_rank_load = (
                    _coerce_ranking_load_result(
                        _load_ranking_snapshots_safe(
                            draft_res.driver_profiles,
                            auth_context=ctx,
                            db_degraded=db_degraded,
                            use_rerun_cache=False,
                            return_load_result=True,
                        )
                    )
                    if bool(draft_res.config.use_rank_priority_mode)
                    else None
                )
                shadow_ranking_snaps, shadow_policy_off, shadow_rank_err = (
                    _unpack_ranking_load_for_solver(draft_res.config, shadow_rank_load)
                )
                if shadow_rank_err:
                    st.session_state.pop("draft_consistency_shadow_result", None)
                    st.error(
                        f"Shadow comparison aborted ({STATUS_RANKING_UNAVAILABLE}): {shadow_rank_err}"
                    )
                    return
                shadow_cfg = draft_res.config
                if shadow_policy_off and bool(shadow_cfg.use_rank_priority_mode):
                    shadow_cfg = deepcopy(draft_res.config)
                    shadow_cfg.use_rank_priority_mode = False
                shadow_preceding = find_immediately_preceding_published_block(
                    draft_cd, published_blocks
                )
                shadow_cutoff = max(0, int(draft_res.config.freeze_before_day_idx))
                shadow_prev: ScheduleResult | None = None
                if shadow_cutoff > 0:
                    shadow_prev = sync_locked_days_into_draft_grid(
                        draft_res=draft_res,
                        lock_source=lock_source_res,
                        freeze_before_day_idx=shadow_cutoff,
                    )
                elif bool(
                    draft_res.config.preserve_existing_schedule
                ) and is_valid_historical_reference_schedule(draft_res):
                    shadow_prev = draft_res

                bundle = run_consistency_shadow_comparison(
                    fleet=draft_res.fleet,
                    drivers=draft_res.driver_profiles,
                    system_params=draft_res.system_params,
                    cycle_dates=draft_cd,
                    config=shadow_cfg,
                    previous_result=shadow_prev,
                    preceding_published_block=shadow_preceding,
                    consistency_reference_blocks=shadow_refs,
                    ranking_snapshots=shadow_ranking_snaps,
                    anchor_to_reference=False,
                    auth_context=ctx,
                )
                st.session_state["draft_consistency_shadow_result"] = {
                    "window_summary": draft_cd.window_summary,
                    "revision_token": rev_token,
                    "bundle": bundle,
                }
            except AuthorizationError as exc:
                st.session_state.pop("draft_consistency_shadow_result", None)
                st.error(str(exc))
                return
            except (
                ValueError,
                SQLAlchemyError,
                DatabaseConfigurationError,
                RuntimeError,
            ):
                st.session_state.pop("draft_consistency_shadow_result", None)
                logger.exception("Consistency shadow comparison failed.")
                st.error("Unable to complete the isolated shadow comparison right now.")
                return

        cached = st.session_state.get("draft_consistency_shadow_result")
        if not isinstance(cached, dict):
            return
        if cached.get("revision_token") != rev_token:
            st.session_state.pop("draft_consistency_shadow_result", None)
            return
        bundle_obj = cached.get("bundle")
        if not isinstance(bundle_obj, ConsistencyShadowComparisonBundle):
            return

        metrics: ConsistencyComparisonMetrics = bundle_obj.metrics
        diag: ConsistencySolveDiagnostics | None = bundle_obj.diagnostics
        proposed_status = str(bundle_obj.proposed_result.status)
        baseline_status = str(bundle_obj.baseline_result.status)
        if not is_solution_status(proposed_status) or not is_solution_status(
            baseline_status
        ):
            failed_parts: list[str] = []
            if not is_solution_status(proposed_status):
                failed_parts.append(f"Proposed status: `{proposed_status}`")
            if not is_solution_status(baseline_status):
                failed_parts.append(f"Baseline status: `{baseline_status}`")
            detail_parts: list[str] = []
            if diag is not None and diag.protection_violations:
                detail_parts.append("; ".join(diag.protection_violations))
            elif diag is not None and diag.fallback_reason:
                detail_parts.append(diag.fallback_reason)
            detail_suffix = f" — {' | '.join(detail_parts)}" if detail_parts else ""
            st.error(
                f"Shadow comparison aborted ({', '.join(failed_parts)}){detail_suffix}"
            )
            return

        st.caption(
            f"**Shadow Result Scope:** {cached.get('window_summary', draft_cd.window_summary)} "
            f"(Read-only evaluation; no schedules modified)"
        )

        # 1. Protection Gate Verdicts
        c1, c2, c3, c4 = st.columns(4)
        with c1:
            st.metric(
                "Final Open Seats",
                f"{metrics.coverage_proposed.total_open_seats}",
                delta=f"{metrics.open_delta_total:+d} vs Baseline ({metrics.coverage_baseline.total_open_seats})",
                delta_color="inverse",
            )
        with c2:
            st.metric(
                "Individual W1/W2 Diffs",
                f"{len(metrics.allocation_diffs)}",
                delta="Protected (0)"
                if not metrics.allocation_diffs
                else "Diff Detected",
                delta_color="off",
            )
        with c3:
            st.metric(
                "Same-Weekday Retention",
                f"{metrics.same_weekday_shift_retention_proposed_pct:.1f}%",
                delta=f"{metrics.same_weekday_shift_retention_proposed_pct - metrics.same_weekday_shift_retention_baseline_pct:+.1f}pp",
            )
        with c4:
            st.metric(
                "Whole-Week Retention",
                f"{metrics.whole_week_retention_proposed_pct:.1f}%",
                delta=f"{metrics.whole_week_retention_proposed_pct - metrics.whole_week_retention_baseline_pct:+.1f}pp",
            )

        summary_rows = [
            {
                "Metric": "Final Open Seats (Total / AM / PM / 2-Crew)",
                "Existing Solver": (
                    f"{metrics.coverage_baseline.total_open_seats} "
                    f"(AM {metrics.coverage_baseline.open_by_shift.get('Morning', 0)}, "
                    f"PM {metrics.coverage_baseline.open_by_shift.get('Afternoon', 0)}, "
                    f"2-Crew {metrics.coverage_baseline.open_2crew_total})"
                ),
                "Consistency Proposed": (
                    f"{metrics.coverage_proposed.total_open_seats} "
                    f"(AM {metrics.coverage_proposed.open_by_shift.get('Morning', 0)}, "
                    f"PM {metrics.coverage_proposed.open_by_shift.get('Afternoon', 0)}, "
                    f"2-Crew {metrics.coverage_proposed.open_2crew_total})"
                ),
            },
            {
                "Metric": "Max Open on Single Date / Weekend Rest Slack",
                "Existing Solver": (
                    f"{metrics.coverage_baseline.max_open_on_single_date} / "
                    f"{metrics.weekend_rest_slack_baseline}"
                ),
                "Consistency Proposed": (
                    f"{metrics.coverage_proposed.max_open_on_single_date} / "
                    f"{metrics.weekend_rest_slack_proposed}"
                ),
            },
            {
                "Metric": "Same-Weekday & Shift Retention / Whole-Week Retention",
                "Existing Solver": (
                    f"{metrics.same_weekday_shift_retention_baseline_pct:.1f}% / "
                    f"{metrics.whole_week_retention_baseline_pct:.1f}%"
                ),
                "Consistency Proposed": (
                    f"{metrics.same_weekday_shift_retention_proposed_pct:.1f}% / "
                    f"{metrics.whole_week_retention_proposed_pct:.1f}%"
                ),
            },
            {
                "Metric": "Recurring Coaching-Day Availability",
                "Existing Solver": f"{metrics.coaching_day_availability_baseline_pct:.1f}%",
                "Consistency Proposed": f"{metrics.coaching_day_availability_proposed_pct:.1f}%",
            },
            {
                "Metric": "Avoidable Changes (Lower-Bound Unavoidable)",
                "Existing Solver": f"{metrics.avoidable_changes_baseline} ({metrics.unavoidable_changes_lower_bound})",
                "Consistency Proposed": f"{metrics.avoidable_changes_proposed} ({metrics.unavoidable_changes_lower_bound})",
            },
            {
                "Metric": "Preferred Vehicle / Consecutive-Day Preference",
                "Existing Solver": (
                    f"{metrics.preferred_vehicle_rate_baseline_pct:.1f}% / "
                    f"{metrics.consecutive_day_pref_rate_baseline_pct:.1f}%"
                ),
                "Consistency Proposed": (
                    f"{metrics.preferred_vehicle_rate_proposed_pct:.1f}% / "
                    f"{metrics.consecutive_day_pref_rate_proposed_pct:.1f}%"
                ),
            },
            {
                "Metric": "Solver Status / Wall-Clock Runtime",
                "Existing Solver": f"{metrics.status_baseline} ({metrics.runtime_baseline_seconds:.2f}s)",
                "Consistency Proposed": f"{metrics.status_proposed} ({metrics.runtime_proposed_seconds:.2f}s)",
            },
        ]
        st.dataframe(
            pd.DataFrame(summary_rows),
            width="stretch",
            hide_index=True,
        )

        if diag is not None and diag.fallback_triggered:
            st.warning(
                f"Runtime protection fallback triggered (`{diag.fallback_reason}`); "
                "validated baseline schedule retained."
            )
        if diag is not None and diag.stage3a_vs_baseline_diffs:
            st.warning(
                f"Detected {len(diag.stage3a_vs_baseline_diffs)} pre-existing Stage 3A vs. "
                "baseline weekly allocation anomaly/anomalies; existing baseline counts were "
                "preserved via hybrid lock per Amendment #3."
            )
        if metrics.preferred_vehicle_2pt_threshold_flag:
            st.warning(
                f"Preferred vehicle rate shifted by {metrics.preferred_vehicle_delta_pct:+.1f}pp "
                "(exceeds 2.0pp diagnostic threshold; stable weekdays & shift windows took priority)."
            )
        if metrics.consecutive_day_3pt_threshold_flag:
            st.warning(
                f"Consecutive-day preference rate shifted by {metrics.consecutive_day_delta_pct:+.1f}pp "
                "(exceeds 3.0pp diagnostic threshold)."
            )
        if metrics.no_gaps_block_violations:
            st.warning(
                f"No-Gaps block violation(s) detected ({len(metrics.no_gaps_block_violations)}): "
                + "; ".join(metrics.no_gaps_block_violations)
            )
        if metrics.weekend_unlocked_shortfalls:
            st.warning(
                f"Unlocked weekend-rest shortfall(s) detected ({len(metrics.weekend_unlocked_shortfalls)}): "
                + "; ".join(metrics.weekend_unlocked_shortfalls)
            )

        if metrics.driver_rows:
            drv_table = [
                {
                    "Driver": r.driver_name,
                    "Shift": r.shift_type,
                    "Rank": r.final_shift_rank
                    if r.final_shift_rank is not None
                    else "—",
                    "Tier": r.tier if r.tier is not None else "—",
                    "Base (W1/W2)": f"{r.baseline_w1}/{r.baseline_w2}",
                    "Prop (W1/W2)": f"{r.proposed_w1}/{r.proposed_w2}",
                    "Delta": f"{r.delta_w1:+d}/{r.delta_w2:+d}",
                    "Prior Days": _format_weekday_indices_short(r.prior_weekdays),
                    "Base W1 Days": _format_weekday_indices_short(
                        r.baseline_w1_weekdays
                    ),
                    "Prop W1 Days": _format_weekday_indices_short(
                        r.proposed_w1_weekdays
                    ),
                    "Avoidable Chg (B→P)": f"{r.baseline_avoidable_changes} → {r.proposed_avoidable_changes}",
                }
                for r in metrics.driver_rows
            ]
            st.dataframe(
                pd.DataFrame(drv_table),
                width="stretch",
                hide_index=True,
            )


DRAFT_BOARD_CONFLICT_KEY: str = "_iboard_draft_conflict"


def _render_draft_board_conflict_banner(current_token: str | None = None) -> None:
    """
    Renders a persisted Draft Sandbox conflict banner and top-level
    `"🔄 Reload Latest Draft"` button that remains reachable after
    `render_interactive_board` deduplicates the conflicting `event_id`.
    """
    raw_conflict = st.session_state.get(DRAFT_BOARD_CONFLICT_KEY)
    conflict_msg = ""
    if isinstance(raw_conflict, dict):
        stale_token = raw_conflict.get("stale_token")
        if (
            current_token is not None
            and isinstance(stale_token, str)
            and stale_token
            and stale_token != current_token
        ):
            st.session_state.pop(DRAFT_BOARD_CONFLICT_KEY, None)
            return
        conflict_msg = str(raw_conflict.get("message") or "").strip()
    elif isinstance(raw_conflict, str):
        conflict_msg = raw_conflict.strip()
    else:
        return

    if not conflict_msg:
        st.session_state.pop(DRAFT_BOARD_CONFLICT_KEY, None)
        return

    st.error(conflict_msg)
    if st.button(
        "🔄 Reload Latest Draft",
        type="primary",
        key="draft_board_conflict_reload_btn",
    ):
        st.session_state.pop(DRAFT_BOARD_CONFLICT_KEY, None)
        _refresh_session_cache_from_db()
        st.rerun()


def _handle_draft_board_save_event(
    event: InteractiveBoardSaveEvent,
    *,
    auth_context: AuthContext,
    expected_saved_at: datetime | None,
    published_blocks: list[tuple[str, str, ScheduleResult, bool]] | None = None,
    flash_notice_target: str = "draft_sandbox",
) -> bool:
    """
    Atomically commits a batch of Manager drag-and-drop edits to Draft Sandbox (`id=2`),
    clears cached `.xlsx` exports, refreshes session cache, and persists stale-draft
    conflicts for top-level reload recovery without overwriting concurrent edits.
    """
    try:
        require_manager(auth_context)
    except AuthorizationError as exc:
        st.error(str(exc))
        return False

    if bool(st.session_state.get("db_read_error", False)):
        st.error(
            "Database is currently in read-only degraded mode. "
            "Draft edits are disabled until connectivity is restored."
        )
        return False

    # Prefer the snapshot token echoed by the board component; fail closed if malformed or missing.
    resolved_saved_at: datetime | None = None
    raw_event_token = (event.version_token or "").strip()
    stale_token_marker = (
        expected_saved_at.isoformat() if expected_saved_at is not None else ""
    )
    if raw_event_token:
        try:
            resolved_saved_at = datetime.fromisoformat(raw_event_token)
        except ValueError:
            st.session_state[DRAFT_BOARD_CONFLICT_KEY] = {
                "message": (
                    "⚠️ Draft Conflict: Draft version token is invalid. "
                    "No changes were written. Reload the latest draft before retrying."
                ),
                "stale_token": stale_token_marker,
            }
            return False
    elif expected_saved_at is not None:
        resolved_saved_at = expected_saved_at
    else:
        st.session_state[DRAFT_BOARD_CONFLICT_KEY] = {
            "message": (
                "⚠️ Draft Conflict: Draft version token is missing. "
                "No changes were written. Reload the latest draft before retrying."
            ),
            "stale_token": stale_token_marker,
        }
        return False

    try:
        commit_res = run_async(
            commit_draft_board_edits_db(
                event.edits,
                auth_context=auth_context,
                expected_saved_at=resolved_saved_at,
                all_blocks=published_blocks,
            )
        )
    except AuthorizationError as exc:
        st.error(str(exc))
        return False
    except BoardConflictError as exc:
        st.session_state[DRAFT_BOARD_CONFLICT_KEY] = {
            "message": (
                f"⚠️ Draft Conflict: {exc} "
                "No changes were written. Reload the latest draft before retrying."
            ),
            "stale_token": stale_token_marker or resolved_saved_at.isoformat(),
        }
        return False
    except BoardEditValidationError as exc:
        st.error(f"Could not apply draft board edits: {exc}")
        return False
    except (
        SQLAlchemyError,
        DatabaseConfigurationError,
        OSError,
        TimeoutError,
        RuntimeError,
    ):
        logger.exception("Failed to commit drag-and-drop Draft Sandbox edits.")
        st.error("Unable to save draft board changes right now. Please try again.")
        return False

    try:
        clear_fn = getattr(_cached_export_draft_schedule_excel, "clear", None)
        if callable(clear_fn):
            clear_fn()
    except (AttributeError, RuntimeError) as exc:
        logger.debug("Skipped draft Excel cache clear after board commit: %s", exc)
    st.session_state.pop(DRAFT_BOARD_CONFLICT_KEY, None)
    _clear_staged_draft_pto(st.session_state)
    _refresh_session_cache_from_db()
    st.session_state[board_flash_notice_key(flash_notice_target)] = (
        f"Saved **{len(commit_res.diff_report.changed_slots)}** drag-and-drop "
        f"change(s) to Draft Sandbox ({commit_res.updated_result.cycle_dates.window_summary})."
    )
    st.rerun()
    return True


def _render_draft_sandbox_tab(is_manager: bool | None = None) -> None:
    """
    Renders the `🧪 Draft Schedule Sandbox (Create & Fine-Tune)` tab with Mid-Cycle Freeze Lock
    enforcement, Cumulative Cycle Shift Accounting, and Read-Only Frozen Day protection.
    Enforces Dispatch Manager authorization before hydrating or mutating Draft state.
    """
    auth_ctx = get_current_auth_context()
    if is_manager is False or not auth_ctx.is_manager:
        st.error(
            "🔒 Dispatch Manager authentication is required to access the Draft Schedule Sandbox."
        )
        return

    db_degraded = bool(st.session_state.get("db_read_error", False))
    if db_degraded:
        st.warning(
            "Database connection is currently degraded. Draft write, publish, and solve actions are temporarily disabled."
        )

    st.markdown(
        """
        <div class="block-banner-card draft">
            <div>
                <div class="block-banner-title">🧪 Private Draft Schedule Sandbox — Invisible to Drivers Until You Publish</div>
                <div class="block-banner-sub">Create a new 2-week block or clone the active cycle for a mid-cycle re-solve, lock completed past days, adjust fleet groundings & PTO, and fine-tune shifts before publishing.</div>
            </div>
            <span class="hub-pill hub-pill-draft">🔒 Manager Sandbox Mode</span>
        </div>
        """,
        unsafe_allow_html=True,
    )

    _render_published_blocks_manager_card(key_suffix="draft_tab")

    draft_payload: dict[str, Any] | None = st.session_state.get("draft_payload")
    published = _get_published_schedule_blocks()
    primary_res: ScheduleResult = st.session_state.schedule_result

    # --------------------------------------------------------------------------
    # Step 1: Initialize / Reset Draft Schedule
    # --------------------------------------------------------------------------
    with st.container(border=True):
        st.markdown("#### 1️⃣ Initialize or Load a Draft Schedule")
        latest_pub_res = published[-1][2] if published else primary_res
        suggested_next_start = latest_pub_res.cycle_dates.week1_start + timedelta(
            days=14
        )

        init_c1, init_c2, init_c3, init_c4 = st.columns([1.15, 1.3, 1.15, 1.1])
        with init_c1:
            next_start_input = st.date_input(
                "New Draft Week 1 Start (Sunday):",
                value=suggested_next_start,
                key="draft_init_start_date",
            )
        with init_c2:
            sync_30d_chk = st.checkbox(
                "Auto-Sync 30-Day Shifts & Priority Boosts from Current Cycle",
                value=True,
                key="draft_init_sync_30d",
            )
            solve_on_init_chk = st.checkbox(
                "Run CP-SAT Solver Immediately on Creation",
                value=True,
                key="draft_init_solve_now",
            )
        with init_c3:
            st.write("")
            if st.button(
                "✨ Create New 2-Week Draft",
                type="primary",
                width="stretch",
                disabled=db_degraded,
                key="btn_create_new_draft",
            ):
                try:
                    new_draft_res, lbl, notes = _initialize_new_draft_result(
                        mode="next_block",
                        custom_start_date=next_start_input,
                        sync_30d_and_boosts=sync_30d_chk,
                        solve_immediately=solve_on_init_chk,
                        auth_context=auth_ctx,
                    )
                    payload = _serialize_schedule_result(
                        new_draft_res, block_label=lbl, notes=notes
                    )
                    run_async(_save_draft_bundle_to_db(payload, auth_context=auth_ctx))
                    _clear_staged_draft_pto(st.session_state)
                    _refresh_session_cache_from_db()
                except (AuthorizationError, ValueError) as exc:
                    st.error(f"Could not create new draft: {exc}")
                except (
                    SQLAlchemyError,
                    DatabaseConfigurationError,
                    OSError,
                    TimeoutError,
                    RuntimeError,
                ):
                    logger.exception("Failed to create and save new draft schedule.")
                    st.error(
                        "Unable to save the new draft schedule right now. Please try again."
                    )
                else:
                    st.success(
                        f"Created new Draft schedule for **{new_draft_res.cycle_dates.window_summary}**!"
                    )
                    st.rerun()
        with init_c4:
            st.write("")
            if st.button(
                "📋 Clone Current Live Schedule into Draft",
                width="stretch",
                disabled=db_degraded,
                key="btn_clone_active_to_draft",
            ):
                try:
                    cloned_res, lbl, notes = _initialize_new_draft_result(
                        mode="clone_active",
                        auth_context=auth_ctx,
                    )
                    payload = _serialize_schedule_result(
                        cloned_res, block_label=lbl, notes=notes
                    )
                    run_async(_save_draft_bundle_to_db(payload, auth_context=auth_ctx))
                    _clear_staged_draft_pto(st.session_state)
                    _refresh_session_cache_from_db()
                except (AuthorizationError, ValueError) as exc:
                    st.error(f"Could not clone active schedule into draft: {exc}")
                except (
                    SQLAlchemyError,
                    DatabaseConfigurationError,
                    OSError,
                    TimeoutError,
                    RuntimeError,
                ):
                    logger.exception(
                        "Failed to clone active schedule into Draft Sandbox."
                    )
                    st.error(
                        "Unable to clone the active schedule right now. Please try again."
                    )
                else:
                    st.success(
                        f"Cloned active schedule (**{cloned_res.cycle_dates.window_summary}**) into Draft Sandbox!"
                    )
                    st.rerun()

    if draft_payload is None:
        st.info(
            "👆 **No active draft in the sandbox yet.** Click **✨ Create New 2-Week Draft** (or **📋 Clone Current Live Schedule into Draft**, or load any Past Schedule from the **📜 Past Schedules** tab) to begin tinkering!"
        )
        return

    draft_res = _deserialize_schedule_result(
        draft_payload,
        fallback_fleet=st.session_state.fleet,
        fallback_drivers=st.session_state.drivers,
        driver_two_person_qualified=st.session_state.get("driver_two_person_qualified"),
        driver_fill_in=st.session_state.get("driver_fill_in"),
    )
    active_roster_now = list(st.session_state.get("drivers") or [])
    if active_roster_now:
        draft_res.driver_profiles = _reconcile_driver_profiles_with_active_roster(
            draft_res,
            active_roster_now,
            preserve_active_roster_profiles=False,
        )
        draft_res.system_params.total_driver_headcount = len(draft_res.driver_profiles)
        draft_res.system_params.morning_drivers_headcount = sum(
            1 for d in draft_res.driver_profiles if d.shift_type == "Morning"
        )
        draft_res.system_params.afternoon_drivers_headcount = sum(
            1 for d in draft_res.driver_profiles if d.shift_type == "Afternoon"
        )
        for d_act in draft_res.driver_profiles:
            for d_i in range(int(draft_res.cycle_dates.cycle_length_days)):
                draft_res.driver_lookup.setdefault((d_act.name, d_i), ("OFF", "—"))
    draft_cd = draft_res.cycle_dates
    draft_label = str(
        draft_payload.get("block_label") or f"Draft: {draft_cd.window_summary}"
    )
    draft_notes = str(draft_payload.get("notes") or "")
    active_freeze_cutoff = max(
        0,
        min(
            int(draft_res.config.freeze_before_day_idx), int(draft_cd.cycle_length_days)
        ),
    )

    # Resolve authoritative published schedule for mid-cycle lock enforcement
    lock_source_res = resolve_authoritative_lock_source(
        draft_cycle_dates=draft_cd,
        published_blocks=published,
        primary_result=primary_res,
        fallback_result=draft_res,
    )
    preceding_pub_block = find_immediately_preceding_published_block(
        draft_cd, published
    )
    locked_state = extract_locked_cycle_state(
        lock_source=lock_source_res,
        fleet=draft_res.fleet,
        drivers=draft_res.driver_profiles,
        num_days=int(draft_cd.cycle_length_days),
        freeze_before_day_idx=active_freeze_cutoff,
        preceding_block=preceding_pub_block,
    )

    # --------------------------------------------------------------------------
    # Step 2: Publish / Stack / Discard Action Bar
    # --------------------------------------------------------------------------
    with st.container(border=True):
        st.markdown(
            f"#### 🚀 Publish or Stack Draft: **{draft_cd.window_summary}** (`{draft_res.status}`)"
        )
        if active_freeze_cutoff > 0:
            cutoff_lbl = draft_cd.day_labels[active_freeze_cutoff - 1][2]
            cutoff_iso = draft_cd.day_labels[active_freeze_cutoff - 1][3]
            st.info(
                f"🔒 **Mid-Cycle Freeze Active (`freeze_before_day_idx = {active_freeze_cutoff}`):** "
                f"Days `0–{active_freeze_cutoff - 1}` (through **{cutoff_lbl}, {cutoff_iso}**) are locked from the published schedule and counted toward all 7–9 shift cycle targets and $>6$ consecutive-day rest guardrails."
            )

        p_col1, p_col2, p_col3, p_col4 = st.columns([1.35, 1.45, 0.95, 0.75])
        with p_col1:
            archive_before_replace = st.checkbox(
                "Auto-archive outgoing primary schedule when replacing",
                value=True,
                key="draft_pub_archive_prev",
            )
            if st.button(
                "🟢 Publish as Primary Active Schedule (Replace Current)",
                type="primary",
                width="stretch",
                disabled=db_degraded,
                key="btn_publish_draft_replace",
            ):
                try:
                    draft_res.status = draft_res.status.replace("DRAFT — ", "").replace(
                        "DRAFT ", ""
                    )
                    _activate_schedule_result_as_primary(
                        draft_res,
                        archive_outgoing=archive_before_replace,
                        outgoing_notes="Auto-archived when publishing new Draft Schedule as Primary",
                        auth_context=auth_ctx,
                    )
                except (AuthorizationError, ValueError) as exc:
                    st.error(f"Could not publish draft schedule: {exc}")
                except (
                    SQLAlchemyError,
                    DatabaseConfigurationError,
                    OSError,
                    TimeoutError,
                    RuntimeError,
                ):
                    logger.exception(
                        "Failed to publish draft schedule as Primary Active."
                    )
                    st.error(
                        "Unable to publish the draft schedule right now. Please try again."
                    )
                else:
                    st.success(
                        f"Published **{draft_cd.window_summary}** as the new Primary Active Schedule!"
                    )
                    st.rerun()
        with p_col2:
            st.caption(
                "Keep the current 2-week schedule active AND add this 2-week block on top so drivers can view & swap shifts across both:"
            )
            if st.button(
                "➕ Publish & Stack on Top of Current Schedule (Multi-Week Live)",
                type="primary",
                width="stretch",
                disabled=db_degraded,
                key="btn_publish_draft_stack",
            ):
                clean_res = deepcopy(draft_res)
                clean_res.status = clean_res.status.replace("DRAFT — ", "").replace(
                    "DRAFT ", ""
                )
                active_roster_drivers = list(st.session_state.get("drivers", []))
                draft_fill_in_map = {
                    d.name: _is_driver_fill_in(d) for d in active_roster_drivers
                }
                active_names = set(draft_fill_in_map.keys())
                for d in clean_res.driver_profiles:
                    if not active_names or d.name in active_names:
                        draft_fill_in_map[d.name] = _is_driver_fill_in(
                            d, result=clean_res
                        )
                try:
                    stacked_out = _add_or_update_stacked_schedule_block(
                        clean_res,
                        block_label=f"Cycle: {clean_res.cycle_dates.window_summary}",
                        notes=draft_notes
                        or "Published as stacked 2-week block from Draft Sandbox",
                        driver_fill_in=draft_fill_in_map,
                        auth_context=auth_ctx,
                    )
                except (AuthorizationError, ValueError) as exc:
                    st.error(str(exc))
                except (
                    SQLAlchemyError,
                    DatabaseConfigurationError,
                    OSError,
                    TimeoutError,
                    RuntimeError,
                ):
                    logger.exception(
                        "Failed to publish and stack draft schedule block."
                    )
                    st.error(
                        "Unable to stack the draft schedule right now. Please try again."
                    )
                else:
                    st.success(
                        f"Stacked **{stacked_out.cycle_dates.window_summary}** on top of the active schedule! Drivers can now view and request swaps across all {len(_get_published_schedule_blocks()) * 2} published weeks."
                    )
                    st.rerun()
        with p_col3:
            st.write("")
            draft_rev_token = _compute_schedule_revision_token(draft_res)
            draft_xlsx_bytes = _cached_export_draft_schedule_excel(
                draft_rev_token, draft_res, auth_context=auth_ctx
            )
            st.download_button(
                label="⬇️ Download Draft (.xlsx)",
                data=draft_xlsx_bytes,
                file_name=f"Draft_Fleet_Hub_Schedule_{draft_cd.week1_start.isoformat()}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                width="stretch",
                key="btn_download_draft_xlsx",
            )
        with p_col4:
            st.write("")
            if st.button(
                "🗑️ Discard Draft",
                width="stretch",
                disabled=db_degraded,
                key="btn_discard_draft",
            ):
                try:
                    run_async(_save_draft_bundle_to_db(None, auth_context=auth_ctx))
                    _clear_staged_draft_pto(st.session_state)
                    _refresh_session_cache_from_db()
                except (AuthorizationError, ValueError) as exc:
                    st.error(f"Could not discard draft: {exc}")
                except (
                    SQLAlchemyError,
                    DatabaseConfigurationError,
                    OSError,
                    TimeoutError,
                    RuntimeError,
                ):
                    logger.exception("Failed to discard draft schedule.")
                    st.error("Unable to discard the draft right now. Please try again.")
                else:
                    st.info("Cleared Draft Sandbox.")
                    st.rerun()

    # --------------------------------------------------------------------------
    # Step 3: Draft Configuration, Solver & Manual Shift Fine-Tuner Sub-Tabs
    # --------------------------------------------------------------------------
    (
        d_sub_tinker,
        d_sub_solver,
        d_sub_compare,
        d_sub_master,
        d_sub_indiv,
        d_sub_scorecard,
    ) = st.tabs(
        [
            "🎯 Manual Shift Fine-Tuner (Edit Cells & Swap Slots)",
            "⚙️ Draft Fleet, PTO & CP-SAT Solver",
            "🔍 Compare vs. Previous / Published",
            "📅 Draft Master Board (Drag & Drop)",
            f"👤 Preview Draft Individual Schedules ({len(draft_res.driver_profiles)})",
            "📊 Draft Target & Variance Scorecard",
        ]
    )

    with d_sub_tinker:
        st.markdown(
            "##### 🎯 Fine-Tune Individual Shift Assignments in Draft (No Re-Solve Required)"
        )
        if active_freeze_cutoff > 0:
            st.warning(
                f"🔒 **Read-Only Past Days:** Days `0–{active_freeze_cutoff - 1}` are frozen by the mid-cycle cutoff (`freeze_before_day_idx = {active_freeze_cutoff}`). "
                f"Only mutable days (`Day {active_freeze_cutoff}+`) can be edited or swapped unless you lower the cutoff in **⚙️ Draft Fleet, PTO & CP-SAT Solver**."
            )
        else:
            st.caption(
                "Directly assign any driver (or `★ OPEN (Unfilled)` / `— GROUNDED`) to a specific vehicle and shift slot, or swap two slots inside the Draft before publishing."
            )
        st.info(
            "Tip: Use the **📅 Draft Master Board (Drag & Drop)** tab for visual drag-and-drop batch editing with Undo."
        )
        with st.expander(
            "🛠️ Legacy Single-Slot & 2-Slot Form Editor (Optional)", expanded=False
        ):
            t_left, t_right = st.columns(2)

            with t_left:  # noqa: SIM117
                with st.container(border=True):
                    st.markdown("**✏️ Single-Slot Assignment Editor**")
                    day_choices = {
                        day_idx: (
                            f"🔒 Day {day_idx}: {day_lbl} (W{wk_num}, {iso_dt}) [FROZEN]"
                            if day_idx < active_freeze_cutoff
                            else f"Day {day_idx}: {day_lbl} (W{wk_num}, {iso_dt})"
                        )
                        for day_idx, wk_num, day_lbl, iso_dt in draft_cd.day_labels
                    }
                    default_edit_day_idx = min(
                        active_freeze_cutoff, len(day_choices) - 1
                    )
                    sel_edit_day = st.selectbox(
                        "1. Select Day:",
                        options=list(day_choices.keys()),
                        index=default_edit_day_idx,
                        format_func=lambda k: day_choices[k],
                        key="draft_cell_day",
                    )
                    is_selected_day_frozen = sel_edit_day < active_freeze_cutoff

                    c_shf, c_veh = st.columns(2)
                    with c_veh:
                        sel_edit_veh = st.selectbox(
                            "2. Vehicle #:",
                            options=[v.vehicle_id for v in draft_res.fleet],
                            format_func=lambda vid: (
                                f"👥 Van {vid} (2-Crew)"
                                if _get_vehicle_crew_size(vid, result=draft_res) == 2
                                else f"Van {vid}"
                            ),
                            key="draft_cell_veh",
                        )
                    draft_cycle_iso = draft_cd.week1_start.isoformat()
                    with c_shf:
                        draft_shift_opts = (
                            [
                                "Morning",
                                f"Morning{SEAT_2_SUFFIX}",
                                "Afternoon",
                                f"Afternoon{SEAT_2_SUFFIX}",
                            ]
                            if _get_vehicle_crew_size(sel_edit_veh, result=draft_res)
                            == 2
                            else ["Morning", "Afternoon"]
                        )
                        sel_edit_shift = st.selectbox(
                            "3. Shift Window / Seat:",
                            options=draft_shift_opts,
                            format_func=lambda s: (
                                f"{s} (Seat 1)"
                                if (
                                    s in ("Morning", "Afternoon")
                                    and len(draft_shift_opts) == 4
                                )
                                else s
                            ),
                            key=_get_single_slot_shift_key(
                                draft_cycle_iso, str(sel_edit_veh)
                            ),
                        )

                    cur_occ = draft_res.grid_lookup.get(
                        (sel_edit_day, sel_edit_veh, sel_edit_shift), OPEN_SHIFT_LABEL
                    )
                    st.info(
                        f"**Current Slot Occupant:** `{cur_occ}` on **{day_choices[sel_edit_day]}** • **{sel_edit_shift}** • **Van {sel_edit_veh}**"
                    )

                    occupant_options = [OPEN_SHIFT_LABEL, "GROUNDED"] + [
                        d.name for d in draft_res.driver_profiles
                    ]
                    draft_blk_tuple = [
                        (
                            draft_cd.week1_start.isoformat(),
                            draft_label,
                            draft_res,
                            False,
                        )
                    ]

                    def _format_draft_occ(opt: str) -> str:
                        if opt == OPEN_SHIFT_LABEL:
                            return "★ OPEN (Unfilled Shift Slot)"
                        if opt == "GROUNDED":
                            return "— GROUNDED (Vehicle Offline)"
                        d_prof = next(
                            (d for d in draft_res.driver_profiles if d.name == opt),
                            None,
                        )
                        cur_shf, cur_v = draft_res.driver_lookup.get(
                            (opt, sel_edit_day), ("OFF", "—")
                        )
                        avail_ok = (
                            d_prof is not None
                            and (
                                calendar_weekday_idx(draft_cd.week1_start, sel_edit_day)
                                in d_prof.available_weekdays
                            )
                            and (sel_edit_day not in d_prof.unavailable_days)
                        )
                        qual_badge = (
                            " • 👥 2-Crew Qualified"
                            if (
                                d_prof
                                and _is_driver_two_person_qualified(
                                    d_prof, result=draft_res
                                )
                            )
                            else (
                                " • 🚫 Not 2-Crew Qualified"
                                if _get_vehicle_crew_size(
                                    sel_edit_veh, result=draft_res
                                )
                                == 2
                                else ""
                            )
                        )
                        shf_tag = f"{d_prof.shift_type}{qual_badge}" if d_prof else ""
                        max_s, _ = _evaluate_driver_consecutive_streak(
                            opt,
                            draft_blk_tuple,
                            target_block_week_of=draft_cd.week1_start.isoformat(),
                            extra_work_days_in_target=[sel_edit_day],
                        )
                        streak_warn = (
                            f" 🚨 [{max_s}d Consecutive Streak (>6d!)]"
                            if max_s > MAX_CONSECUTIVE_DAYS_LIMIT
                            else ""
                        )
                        if is_worked_driver_lookup_entry(cur_shf, cur_v):
                            return f"👤 {opt} ({shf_tag}) — ⚠️ Working {cur_shf} Van {cur_v} today{streak_warn}"
                        if not avail_ok:
                            return f"👤 {opt} ({shf_tag}) — 🚫 Marked Unavailable/PTO today{streak_warn}"
                        return f"👤 {opt} ({shf_tag}) — 🟢 Off & Available today{streak_warn}"

                    default_occ_idx = (
                        occupant_options.index(cur_occ)
                        if cur_occ in occupant_options
                        else 0
                    )
                    new_occ_val = st.selectbox(
                        "4. New Driver / Status for This Slot:",
                        options=occupant_options,
                        index=default_occ_idx,
                        format_func=_format_draft_occ,
                        disabled=is_selected_day_frozen,
                        key=_get_single_slot_occupant_key(
                            draft_cycle_iso,
                            int(sel_edit_day),
                            str(sel_edit_veh),
                            str(sel_edit_shift),
                        ),
                    )

                    if st.button(
                        "🔒 Day Frozen by Mid-Cycle Cutoff"
                        if is_selected_day_frozen
                        else "✅ Apply Slot Change to Draft",
                        type="primary",
                        width="stretch",
                        disabled=is_selected_day_frozen or db_degraded,
                        key="btn_apply_draft_cell",
                    ):
                        try:
                            grid_mut = dict(draft_res.grid_lookup)
                            if new_occ_val not in (OPEN_SHIFT_LABEL, "GROUNDED"):
                                for (t_k, v_k, s_k), occ_k in list(grid_mut.items()):
                                    if (
                                        t_k == sel_edit_day
                                        and occ_k == new_occ_val
                                        and (
                                            v_k != sel_edit_veh or s_k != sel_edit_shift
                                        )
                                    ):
                                        grid_mut[(t_k, v_k, s_k)] = OPEN_SHIFT_LABEL
                            grid_mut[(sel_edit_day, sel_edit_veh, sel_edit_shift)] = (
                                new_occ_val
                            )
                            assignments, clean_grid, driver_lookup = (
                                _rebuild_assignments_and_lookups_from_grid(
                                    grid_mut,
                                    draft_res.fleet,
                                    draft_res.driver_profiles,
                                    draft_cd,
                                )
                            )
                            draft_res.assignments = assignments
                            draft_res.grid_lookup = clean_grid
                            draft_res.driver_lookup = driver_lookup
                            draft_res.status = "DRAFT (Manually Fine-Tuned)"
                            updated_payload = _serialize_schedule_result(
                                draft_res, block_label=draft_label, notes=draft_notes
                            )
                            run_async(
                                _save_draft_bundle_to_db(
                                    updated_payload, auth_context=auth_ctx
                                )
                            )
                            _refresh_session_cache_from_db()
                        except (AuthorizationError, ValueError) as exc:
                            st.error(f"Could not save slot change: {exc}")
                        except (
                            SQLAlchemyError,
                            DatabaseConfigurationError,
                            OSError,
                            TimeoutError,
                            RuntimeError,
                        ):
                            logger.exception("Failed to save manual draft slot change.")
                            st.error(
                                "Unable to save the slot change right now. Please try again."
                            )
                        else:
                            st.success(
                                f"Updated **{day_choices[sel_edit_day]} • {sel_edit_shift} • Van {sel_edit_veh}** → **{new_occ_val}** in Draft!"
                            )
                            st.rerun()

            with t_right:  # noqa: SIM117
                with st.container(border=True):
                    st.markdown(
                        "**⇄ Quick 2-Slot Swap Inside Draft (Unlocked Days Only)**"
                    )
                    all_active_draft_slots: list[tuple[int, str, str, str]] = []
                    for day_idx, wk_num, day_lbl, iso_dt in draft_cd.day_labels:
                        if day_idx < active_freeze_cutoff:
                            continue
                        for shf in ("Morning", "Afternoon"):
                            for v_spec in draft_res.fleet:
                                if not v_spec.is_active_on_day(day_idx):
                                    continue
                                c_size = _get_vehicle_crew_size(
                                    v_spec, result=draft_res
                                )
                                s_keys = (
                                    [shf, f"{shf}{SEAT_2_SUFFIX}"]
                                    if c_size == 2
                                    else [shf]
                                )
                                for s_k in s_keys:
                                    occ = draft_res.grid_lookup.get(
                                        (day_idx, v_spec.vehicle_id, s_k),
                                        OPEN_SHIFT_LABEL,
                                    )
                                    if occ != "GROUNDED":
                                        disp = f"Day {day_idx} ({day_lbl}, {iso_dt}) • {s_k} • Van {v_spec.vehicle_id} — [{occ}]"
                                        all_active_draft_slots.append(
                                            (day_idx, v_spec.vehicle_id, s_k, disp)
                                        )

                    if all_active_draft_slots:
                        swap_scope = f"{_slugify_widget_token(draft_cd.week1_start.isoformat())}_f{active_freeze_cutoff}"
                        slot_a_idx = st.selectbox(
                            "Slot A:",
                            options=list(range(len(all_active_draft_slots))),
                            format_func=lambda i: all_active_draft_slots[i][3],
                            key=f"draft_swap_slot_a_{swap_scope}",
                        )
                        slot_b_idx = st.selectbox(
                            "Slot B:",
                            options=list(range(len(all_active_draft_slots))),
                            index=min(1, len(all_active_draft_slots) - 1),
                            format_func=lambda i: all_active_draft_slots[i][3],
                            key=f"draft_swap_slot_b_{swap_scope}",
                        )
                        if st.button(
                            "⇄ Swap Slot A & Slot B in Draft",
                            type="primary",
                            width="stretch",
                            disabled=db_degraded,
                            key="btn_swap_draft_slots",
                        ):
                            da, va, sa, _ = all_active_draft_slots[slot_a_idx]
                            db_idx, vb, sb, _ = all_active_draft_slots[slot_b_idx]
                            swap_err = _validate_draft_two_slot_swap(
                                draft_res.grid_lookup,
                                (da, va, sa),
                                (db_idx, vb, sb),
                            )
                            if swap_err:
                                st.error(swap_err)
                            else:
                                try:
                                    grid_mut = dict(draft_res.grid_lookup)
                                    occ_a = grid_mut.get((da, va, sa), OPEN_SHIFT_LABEL)
                                    occ_b = grid_mut.get(
                                        (db_idx, vb, sb), OPEN_SHIFT_LABEL
                                    )
                                    grid_mut[(da, va, sa)] = occ_b
                                    grid_mut[(db_idx, vb, sb)] = occ_a
                                    assignments, clean_grid, driver_lookup = (
                                        _rebuild_assignments_and_lookups_from_grid(
                                            grid_mut,
                                            draft_res.fleet,
                                            draft_res.driver_profiles,
                                            draft_cd,
                                        )
                                    )
                                    draft_res.assignments = assignments
                                    draft_res.grid_lookup = clean_grid
                                    draft_res.driver_lookup = driver_lookup
                                    draft_res.status = "DRAFT (Manually Fine-Tuned)"
                                    updated_payload = _serialize_schedule_result(
                                        draft_res,
                                        block_label=draft_label,
                                        notes=draft_notes,
                                    )
                                    run_async(
                                        _save_draft_bundle_to_db(
                                            updated_payload, auth_context=auth_ctx
                                        )
                                    )
                                    _refresh_session_cache_from_db()
                                except (AuthorizationError, ValueError) as exc:
                                    st.error(f"Could not swap draft slots: {exc}")
                                except (
                                    SQLAlchemyError,
                                    DatabaseConfigurationError,
                                    OSError,
                                    TimeoutError,
                                    RuntimeError,
                                ):
                                    logger.exception(
                                        "Failed to save 2-slot swap in Draft Sandbox."
                                    )
                                    st.error(
                                        "Unable to save the slot swap right now. Please try again."
                                    )
                                else:
                                    st.success(
                                        f"Swapped **{occ_a}** (Van {va}) ⇄ **{occ_b}** (Van {vb}) in Draft!"
                                    )
                                    st.rerun()
                    else:
                        st.info(
                            "All days in this cycle are currently frozen. Lower the freeze cutoff to swap slots."
                        )

    with d_sub_solver:
        st.markdown(
            "##### ⚙️ Edit Draft Cycle Dates, Mid-Cycle Freeze Cutoff, Fleet Status, Driver Targets/PTO & Run CP-SAT Solver"
        )
        sc1, sc2 = st.columns([1.25, 1.0])
        with sc2:
            new_draft_start = st.date_input(
                "Draft Week 1 Start Date (Sunday):",
                value=draft_cd.week1_start,
                key="draft_edit_week1_start",
            )
            preview_draft_cd = CycleDateConfig(
                week1_start=new_draft_start, cycle_length_days=14
            )

            freeze_options: dict[int, str] = {
                0: "0 — No Freeze (Optimize Full 14-Day Cycle)"
            }
            for d_idx, wk_num, d_lbl, iso_dt in preview_draft_cd.day_labels:
                if d_idx > 0:
                    prev_lbl = preview_draft_cd.day_labels[d_idx - 1][2]
                    freeze_options[d_idx] = (
                        f"Day {d_idx} ({d_lbl}, {iso_dt}) — Lock Days 0–{d_idx - 1} (thru {prev_lbl})"
                    )
            freeze_options[14] = "14 — Lock Entire 14-Day Cycle (Days 0–13 Frozen)"

            fc_col1, fc_col2 = st.columns([1.65, 0.85])
            with fc_col2:
                st.write("")
                if st.button(
                    "📅 Cutoff = Today",
                    width="stretch",
                    disabled=db_degraded,
                    key="btn_draft_cutoff_today",
                ):
                    try:
                        inferred = _infer_default_mid_cycle_cutoff(preview_draft_cd)
                        synced_draft = deepcopy(draft_res)
                        synced_draft.config.freeze_before_day_idx = inferred
                        synced = sync_locked_days_into_draft_grid(
                            synced_draft, lock_source_res, inferred
                        )
                        run_async(
                            _save_draft_bundle_to_db(
                                _serialize_schedule_result(
                                    synced, block_label=draft_label, notes=draft_notes
                                ),
                                auth_context=auth_ctx,
                            )
                        )
                        st.session_state["draft_freeze_cutoff_select"] = inferred
                        _refresh_session_cache_from_db()
                    except (AuthorizationError, ValueError) as exc:
                        st.error(f"Could not update freeze cutoff: {exc}")
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception(
                            "Failed to persist mid-cycle cutoff in Draft Sandbox."
                        )
                        st.error(
                            "Unable to update the freeze cutoff right now. Please try again."
                        )
                    else:
                        st.rerun()

            with fc_col1:
                sel_freeze_cutoff = st.selectbox(
                    "🔒 Mid-Cycle Re-Optimization Cutoff (`freeze_before_day_idx`):",
                    options=list(freeze_options.keys()),
                    index=list(freeze_options.keys()).index(active_freeze_cutoff)
                    if active_freeze_cutoff in freeze_options
                    else 0,
                    format_func=lambda k: freeze_options[k],
                    key="draft_freeze_cutoff_select",
                )

            pull_locked_from_published = st.checkbox(
                "Pull Locked Past Days (< Cutoff) from Published Active Schedule",
                value=True,
                disabled=(sel_freeze_cutoff == 0),
                key="draft_pull_locked_from_pub_chk",
            )
            draft_solve_time = st.slider(
                "Draft CP-SAT Max Solve Time (s)",
                1.0,
                60.0,
                float(draft_res.config.time_limit_seconds),
                1.0,
                key="draft_solve_time_slider",
            )
            draft_strict_wk = st.checkbox(
                "Lock Exact W1/W2 Weekly Split in Draft",
                value=bool(draft_res.config.enforce_exact_weekly_targets),
                key="draft_strict_wk_chk",
            )
            draft_preserve = st.checkbox(
                "Minimize Changes to Unlocked Draft Assignments (d >= Cutoff)",
                value=bool(draft_res.config.preserve_existing_schedule)
                or (sel_freeze_cutoff > 0),
                key="draft_preserve_chk",
            )
            draft_use_rank_priority = st.checkbox(
                "Rank-Prioritized Shift Allocation (Draft A/B Toggle)",
                value=bool(draft_res.config.use_rank_priority_mode),
                key="draft_use_rank_priority_chk",
                help=(
                    "ON: Solve this Draft using hierarchical driver rankings — Attendance "
                    "Priority Tiers (Tier 1 before Tier 2, scaled bounds, Hard Floors) with "
                    "within-tier Performance Scores (when Ranking Policy is enabled in "
                    "🏆 Driver Rankings & Priority). "
                    "OFF: Solve in Legacy Fair-Share mode for side-by-side A/B comparison (`D-013c`)."
                ),
            )
            if is_schedule_consistency_env_enabled():
                draft_enable_consistency = st.checkbox(
                    "Stabilize Week-to-Week Working Days (Stage 3B)",
                    value=bool(draft_res.config.enable_schedule_consistency),
                    key="draft_enable_schedule_consistency_chk",
                    help=(
                        "Optimizes week-to-week calendar-weekday consistency AFTER locking "
                        "coverage, weekend rest, and individual weekly shift allocations (`D-016`)."
                    ),
                )
            else:
                draft_enable_consistency = False

        with sc1:
            g_day_options = _build_grounding_day_options(preview_draft_cd)
            draft_fleet_rows = []
            for v in draft_res.fleet:
                g_from_str = _default_grounding_day_label(
                    v,
                    preview_draft_cd,
                    int(sel_freeze_cutoff),
                )
                draft_fleet_rows.append(
                    {
                        "Vehicle ID": v.vehicle_id,
                        "Status": v.status,
                        "Grounded From Day": g_from_str,
                        "Crew Size (1 or 2)": _get_vehicle_crew_size(
                            v, result=draft_res
                        ),
                        "Shifts/Day": int(v.shifts_per_day),
                        "2-Week Demand": v.two_week_shift_demand,
                    }
                )
            edited_draft_fleet = st.data_editor(
                pd.DataFrame(draft_fleet_rows),
                width="stretch",
                hide_index=True,
                disabled=["Vehicle ID", "2-Week Demand"],
                column_config={
                    "Status": st.column_config.SelectboxColumn(
                        "Status", options=["Active", "Grounded"], required=True
                    ),
                    "Grounded From Day": st.column_config.SelectboxColumn(
                        "Grounded From Day",
                        options=g_day_options,
                        required=True,
                        help="When Status is Grounded, days prior to Grounded From Day stay Active/Locked.",
                    ),
                    "Crew Size (1 or 2)": st.column_config.SelectboxColumn(
                        "Crew Size (1 or 2)", options=[1, 2], required=True
                    ),
                    "Shifts/Day": st.column_config.NumberColumn(
                        "Shifts/Day", min_value=1, max_value=4, step=1
                    ),
                },
                key="draft_fleet_editor",
            )

        # Preview scaled targets and locked shift counts (reusing `locked_state` when inputs match)
        preview_lock_src = lock_source_res if pull_locked_from_published else draft_res
        preview_cycle_len = int(preview_draft_cd.cycle_length_days)
        if (
            int(sel_freeze_cutoff) == active_freeze_cutoff
            and preview_lock_src is lock_source_res
            and preview_cycle_len == int(draft_cd.cycle_length_days)
        ):
            preview_locked_state = locked_state
        else:
            preview_locked_state = extract_locked_cycle_state(
                lock_source=preview_lock_src,
                fleet=draft_res.fleet,
                drivers=draft_res.driver_profiles,
                num_days=preview_cycle_len,
                freeze_before_day_idx=int(sel_freeze_cutoff),
                preceding_block=preceding_pub_block,
            )
        preview_crew_map = {
            str(r["Vehicle ID"]): _normalize_crew_size(r.get("Crew Size (1 or 2)", 1))
            for _, r in edited_draft_fleet.iterrows()
        }
        preview_fleet_specs = resolve_fleet_grounding_for_mid_cycle(
            edited_fleet_df=edited_draft_fleet,
            old_fleet=draft_res.fleet,
            freeze_cutoff=int(sel_freeze_cutoff),
            lock_source=preview_lock_src,
        )
        preview_snapshots = (
            _load_ranking_snapshots_safe(
                list(draft_res.driver_profiles),
                auth_context=auth_ctx,
                db_degraded=db_degraded,
            )
            or {}
        )
        preview_scaled_targets = compute_crew_aware_scaled_targets(
            fleet=preview_fleet_specs,
            drivers=draft_res.driver_profiles,
            veh_crew_sizes=preview_crew_map,
            locked_state=preview_locked_state,
            num_days=preview_cycle_len,
            cycle_dates=preview_draft_cd,
            ranking_snapshots=(
                preview_snapshots
                if (draft_use_rank_priority and preview_snapshots)
                else None
            ),
            use_rank_priority_mode=bool(draft_use_rank_priority and preview_snapshots),
        )

        st.markdown(
            "###### Draft Driver Targets, Cumulative Locked Shifts (`< Cutoff`), Weekday Availability (`Sun..Sat`) & PTO"
        )
        draft_drv_rows = []
        for d in draft_res.driver_profiles:
            avail_s = set(d.available_weekdays)
            locked_cnt = preview_locked_state.locked_2wk_counts.get(d.name, 0)
            unlocked_cnt = sum(
                1
                for t in range(int(sel_freeze_cutoff), preview_cycle_len)
                if is_worked_driver_lookup_entry(
                    draft_res.driver_lookup.get((d.name, t), ("OFF", "—"))
                )
            )
            eff_2wk_t, _, _ = preview_scaled_targets.get(
                d.name, (int(d.target_2wk), int(d.target_w1), int(d.target_w2))
            )
            rank_lbl, tier_lbl, perf_score_lbl, eff_bounds_lbl = _format_rank_preview(
                preview_snapshots.get(d.name)
            )
            draft_drv_rows.append(
                {
                    "Driver Name": d.name,
                    "Shift": d.shift_type,
                    "2-Person Qualified 👥": _is_driver_two_person_qualified(
                        d, result=draft_res
                    ),
                    "Fill-In 🔄": _is_driver_fill_in(d, result=draft_res),
                    "Priority Boost ⭐": bool(d.priority_boost),
                    "Last 30d Shifts": int(d.last_30_days_shifts),
                    "Sun": 0 in avail_s,
                    "Mon": 1 in avail_s,
                    "Tue": 2 in avail_s,
                    "Wed": 3 in avail_s,
                    "Thu": 4 in avail_s,
                    "Fri": 5 in avail_s,
                    "Sat": 6 in avail_s,
                    "Consecutive": bool(d.require_consecutive_days),
                    "Min Wknd Off": int(d.min_weekend_days_off),
                    "Shift Rank": rank_lbl,
                    "Tier": tier_lbl,
                    "Performance Score": perf_score_lbl,
                    "Eff Min–Max": eff_bounds_lbl,
                    "Hard Floor": int(d.hard_min_wkly),
                    "Min Wkly": int(d.min_wkly),
                    "Max Wkly": int(d.max_wkly),
                    "2-Wk Target": int(d.target_2wk),
                    "Scaled 2-Wk Target": int(eff_2wk_t),
                    "W1 Target": int(d.target_w1),
                    "W2 Target": int(d.target_w2),
                    "Locked (< Cutoff)": int(locked_cnt),
                    "Draft Actual": int(locked_cnt + unlocked_cnt),
                    "Preferred Vehicles": ", ".join(d.preferred_vehicles),
                }
            )
        edited_draft_drivers = st.data_editor(
            pd.DataFrame(draft_drv_rows),
            width="stretch",
            hide_index=True,
            height=520,
            disabled=[
                "Driver Name",
                "Shift Rank",
                "Tier",
                "Performance Score",
                "Eff Min–Max",
                "Scaled 2-Wk Target",
                "Locked (< Cutoff)",
                "Draft Actual",
            ],
            column_config=_build_draft_driver_editor_column_config(),
            key="draft_drivers_editor",
        )

        # Multi-driver staged PTO selector for Draft (preserves edits across driver switches)
        pto_context_token = (
            f"{draft_cd.week1_start.isoformat()}|{draft_payload.get('saved_at', '')}"
        )
        staged_pto_map = _sync_staged_draft_pto(
            st.session_state,
            pto_context_token,
            draft_res.driver_profiles,
        )
        pto_c1, pto_c2 = st.columns([1.1, 1.9])
        with pto_c1:
            draft_pto_drv = st.selectbox(
                "Driver Specific-Date PTO Blackouts (in Draft):",
                options=[d.name for d in draft_res.driver_profiles],
                key="draft_pto_drv_select",
            )
        draft_pto_prof = next(
            d for d in draft_res.driver_profiles if d.name == draft_pto_drv
        )
        draft_day_opts = {
            f"{lbl} ({iso}) [Day {idx}]": idx
            for idx, _, lbl, iso in preview_draft_cd.day_labels
        }
        staged_for_drv = staged_pto_map.get(
            draft_pto_drv, draft_pto_prof.unavailable_days
        )
        default_draft_pto = [
            f"{lbl} ({iso}) [Day {idx}]"
            for idx, _, lbl, iso in preview_draft_cd.day_labels
            if idx in staged_for_drv
        ]
        with pto_c2:
            sel_draft_pto = st.multiselect(
                f"Dates {draft_pto_drv} Cannot Work in Draft ({preview_draft_cd.window_summary}):",
                options=list(draft_day_opts.keys()),
                default=default_draft_pto,
                key=_get_draft_pto_widget_key(
                    preview_draft_cd.week1_start.isoformat(), str(draft_pto_drv)
                ),
            )
        _record_staged_draft_pto(
            st.session_state,
            str(draft_pto_drv),
            [draft_day_opts[k] for k in sel_draft_pto],
        )

        db_btn1, db_btn2 = st.columns(2)
        with db_btn1:
            save_draft_only = st.button(
                "💾 Save Draft Parameters & Sync Frozen Days (Without Re-Solving)",
                width="stretch",
                disabled=db_degraded,
                key="btn_save_draft_params_only",
            )
        with db_btn2:
            solve_draft_now = st.button(
                "🚀 Save Draft Parameters & Run CP-SAT Solver on Draft",
                type="primary",
                width="stretch",
                disabled=db_degraded,
                key="btn_solve_draft_cp_sat",
            )

        if save_draft_only or solve_draft_now:
            chosen_cutoff = int(sel_freeze_cutoff)
            effective_lock_src = (
                lock_source_res
                if (
                    chosen_cutoff > 0
                    and pull_locked_from_published
                    and lock_source_res is not None
                )
                else draft_res
            )

            new_d_fleet = resolve_fleet_grounding_for_mid_cycle(
                edited_fleet_df=edited_draft_fleet,
                old_fleet=draft_res.fleet,
                freeze_cutoff=chosen_cutoff,
                lock_source=effective_lock_src,
            )

            valid_draft_vehicle_ids = {v.vehicle_id for v in new_d_fleet}
            old_d_map = {d.name: d for d in draft_res.driver_profiles}
            valid_draft_day_indices = set(draft_day_opts.values())
            new_d_drivers: list[DriverProfile] = []
            for _, r in edited_draft_drivers.iterrows():
                d_name = str(r["Driver Name"])
                old_d = old_d_map[d_name]
                avail_wkdays = [
                    idx
                    for idx, col in enumerate(
                        ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
                    )
                    if bool(r[col])
                ]
                pref_vehs = [
                    v.strip()
                    for v in str(r["Preferred Vehicles"]).split(",")
                    if v.strip() in valid_draft_vehicle_ids
                ]
                unavail_list = _resolve_driver_unavailable_days_for_save(
                    d_name,
                    old_d.unavailable_days,
                    staged_pto_map,
                    valid_draft_day_indices,
                )
                avail_cnt = len(avail_wkdays)
                clamped_min_wkly, clamped_max_wkly = _clamp_weekly_shift_bounds(
                    int(r["Min Wkly"]), int(r["Max Wkly"]), avail_cnt
                )
                clamped_hard_min_wkly = _clamp_hard_min_wkly(
                    r.get("Hard Floor", old_d.hard_min_wkly),
                    clamped_min_wkly,
                )
                new_d_drivers.append(
                    _set_driver_fill_in_attr(
                        _set_driver_qualified_attr(
                            DriverProfile(
                                name=d_name,
                                shift_type=str(r["Shift"]),
                                status=old_d.status,
                                avail_days_per_wk=avail_cnt,
                                min_wkly=clamped_min_wkly,
                                max_wkly=clamped_max_wkly,
                                hard_min_wkly=clamped_hard_min_wkly,
                                target_2wk=int(r["2-Wk Target"]),
                                target_w1=int(r["W1 Target"]),
                                target_w2=int(r["W2 Target"]),
                                preferred_vehicles=pref_vehs,
                                available_weekdays=avail_wkdays,
                                unavailable_days=unavail_list,
                                require_consecutive_days=bool(r["Consecutive"]),
                                min_weekend_days_off=int(r["Min Wknd Off"]),
                                max_consecutive_days=old_d.max_consecutive_days,
                                priority_boost=bool(r["Priority Boost ⭐"]),
                                previous_cycle_shifts=old_d.previous_cycle_shifts,
                                last_30_days_shifts=int(r["Last 30d Shifts"]),
                                custom_notes=old_d.custom_notes,
                            ),
                            bool(r.get("2-Person Qualified 👥", False)),
                        ),
                        bool(r.get("Fill-In 🔄", False)),
                    )
                )

            new_d_cfg = deepcopy(draft_res.config)
            new_d_cfg.time_limit_seconds = float(draft_solve_time)
            new_d_cfg.enforce_exact_weekly_targets = bool(draft_strict_wk)
            new_d_cfg.preserve_existing_schedule = bool(draft_preserve)
            new_d_cfg.use_rank_priority_mode = bool(draft_use_rank_priority)
            new_d_cfg.enable_schedule_consistency = bool(draft_enable_consistency)
            new_d_cfg.freeze_before_day_idx = chosen_cutoff

            # Merge locked days (< chosen_cutoff) from effective_lock_src into reference schedule before solving
            base_ref_schedule = sync_locked_days_into_draft_grid(
                draft_res=draft_res,
                lock_source=effective_lock_src,
                freeze_before_day_idx=chosen_cutoff,
            )

            solve_failed_msg: str | None = None
            if solve_draft_now:
                draft_rank_load = (
                    _coerce_ranking_load_result(
                        _load_ranking_snapshots_safe(
                            new_d_drivers,
                            auth_context=auth_ctx,
                            db_degraded=db_degraded,
                            use_rerun_cache=False,
                            return_load_result=True,
                        )
                    )
                    if bool(new_d_cfg.use_rank_priority_mode)
                    else None
                )
                draft_ranking_snapshots, draft_policy_off, draft_ranking_err = (
                    _unpack_ranking_load_for_solver(new_d_cfg, draft_rank_load)
                )
                draft_preceding_blk = find_immediately_preceding_published_block(
                    preview_draft_cd, published
                )
                draft_consistency_refs = resolve_consistency_reference_blocks(
                    preview_draft_cd,
                    published,
                    archive_snapshots_map=st.session_state.get("archive_snapshots_map"),
                )
                prev_for_draft_solve = (
                    base_ref_schedule
                    if (
                        chosen_cutoff > 0
                        or (
                            draft_preserve
                            and is_valid_historical_reference_schedule(
                                base_ref_schedule
                            )
                        )
                    )
                    else None
                )
                solver = FleetScheduleSolver(
                    fleet=new_d_fleet,
                    drivers=new_d_drivers,
                    system_params=draft_res.system_params,
                    cycle_dates=preview_draft_cd,
                    config=new_d_cfg,
                    previous_result=prev_for_draft_solve,
                    preceding_published_block=draft_preceding_blk,
                    ranking_snapshots=draft_ranking_snapshots,
                    consistency_reference_blocks=draft_consistency_refs,
                    ranking_policy_disabled=draft_policy_off,
                    ranking_load_error=draft_ranking_err,
                )
                solved_draft = solver.solve(anchor_to_reference=False)
                if not is_solution_status(solved_draft.status):
                    solve_failed_msg = (
                        f"Draft solve did not produce a verified solution ({solved_draft.status}); "
                        "existing Draft Sandbox was not overwritten."
                    )
                    target_to_save = draft_res
                else:
                    solved_draft.status = f"DRAFT — {solved_draft.status}"
                    target_to_save = solved_draft
            else:
                assignments, clean_grid, driver_lookup = (
                    _rebuild_assignments_and_lookups_from_grid(
                        base_ref_schedule.grid_lookup,
                        new_d_fleet,
                        new_d_drivers,
                        preview_draft_cd,
                    )
                )
                target_to_save = ScheduleResult(
                    status=draft_res.status,
                    objective_value=draft_res.objective_value,
                    solve_time_seconds=draft_res.solve_time_seconds,
                    fleet=new_d_fleet,
                    system_params=draft_res.system_params,
                    cycle_dates=preview_draft_cd,
                    driver_profiles=new_d_drivers,
                    assignments=assignments,
                    grid_lookup=clean_grid,
                    driver_lookup=driver_lookup,
                    config=new_d_cfg,
                )

            if solve_failed_msg is not None:
                st.error(solve_failed_msg)
            else:
                new_lbl = f"Upcoming Cycle Draft: {preview_draft_cd.window_summary}"
                try:
                    run_async(
                        _save_draft_bundle_to_db(
                            _serialize_schedule_result(
                                target_to_save, block_label=new_lbl, notes=draft_notes
                            ),
                            auth_context=auth_ctx,
                        )
                    )
                    _clear_staged_draft_pto(st.session_state)
                    _refresh_session_cache_from_db()
                except (AuthorizationError, ValueError) as exc:
                    st.error(f"Could not save draft schedule: {exc}")
                except (
                    SQLAlchemyError,
                    DatabaseConfigurationError,
                    OSError,
                    TimeoutError,
                    RuntimeError,
                ):
                    logger.exception(
                        "Failed to persist Draft Sandbox parameters/solve."
                    )
                    st.error(
                        "Unable to save the draft schedule right now. Please try again."
                    )
                else:
                    st.success(
                        f"{'Solved and saved' if solve_draft_now else 'Saved'} Draft Schedule ({preview_draft_cd.window_summary}) in Sandbox!"
                    )
                    st.rerun()

    with d_sub_compare:
        compare_refs: list[tuple[str, ScheduleResult]] = []
        seen_ref_keys: set[str] = set()
        if lock_source_res is not None and lock_source_res is not draft_res:
            lk_key = lock_source_res.cycle_dates.week1_start.isoformat()
            compare_refs.append(
                (
                    f"Published Matching Cycle ({lock_source_res.cycle_dates.window_summary})",
                    lock_source_res,
                )
            )
            seen_ref_keys.add(lk_key)
        if primary_res is not None:
            p_key = primary_res.cycle_dates.week1_start.isoformat()
            if p_key not in seen_ref_keys:
                compare_refs.append(
                    (
                        f"Primary Active Schedule ({primary_res.cycle_dates.window_summary})",
                        primary_res,
                    )
                )
                seen_ref_keys.add(p_key)
        for b_id, b_lbl, b_res, _ in published:
            if b_id not in seen_ref_keys:
                compare_refs.append((f"Published Block: {b_lbl}", b_res))
                seen_ref_keys.add(b_id)
        _render_draft_comparison_section(
            draft_res,
            compare_refs,
            key_prefix=f"draft_diff_{_slugify_widget_token(draft_cd.week1_start.isoformat())}",
            is_manager=True,
        )
        st.divider()
        _render_consistency_shadow_comparison_section(
            draft_res=draft_res,
            published_blocks=published,
            lock_source_res=lock_source_res,
            auth_context=auth_ctx,
            db_degraded=db_degraded,
        )

    with d_sub_master:
        if active_freeze_cutoff > 0:
            frozen_pills = " • ".join(
                f"🔒 Day {idx} ({lbl})"
                for idx, _, lbl, _ in draft_cd.day_labels[:active_freeze_cutoff]
            )
            st.caption(f"**Frozen Historical Horizon (Read-Only):** {frozen_pills}")
        # Bind the hydrated snapshot token paired with `draft_payload` rather than re-querying DB.
        raw_draft_saved_at = st.session_state.get("_draft_schedule_saved_at")
        draft_saved_at: datetime | None = None
        if isinstance(raw_draft_saved_at, datetime):
            draft_saved_at = raw_draft_saved_at
        elif isinstance(raw_draft_saved_at, str) and raw_draft_saved_at.strip():
            try:
                draft_saved_at = datetime.fromisoformat(raw_draft_saved_at.strip())
            except ValueError:
                draft_saved_at = None

        def _on_draft_save(ev: InteractiveBoardSaveEvent) -> None:
            _handle_draft_board_save_event(
                ev,
                auth_context=auth_ctx,
                expected_saved_at=draft_saved_at,
                published_blocks=published,
            )

        draft_token_str = (
            draft_saved_at.isoformat() if draft_saved_at is not None else None
        )
        _render_master_schedule_section(
            draft_res,
            draft_cd,
            key_prefix="draft_sandbox",
            is_manager=True,
            board_mode="manager_draft_edit",
            version_token=draft_token_str,
            on_draft_save_event=_on_draft_save,
        )
        _render_draft_board_conflict_banner(current_token=draft_token_str)

    with d_sub_indiv:
        d_names = [
            d.name for d in sorted(draft_res.driver_profiles, key=lambda x: x.name)
        ]
        sel_d_col, _ = st.columns([1.2, 2.0])
        with sel_d_col:
            sel_draft_drv = st.selectbox(
                "Select Driver to Preview in Draft:",
                options=d_names,
                key="draft_indiv_driver_select",
            )
        _render_individual_driver_schedule_view(
            draft_res,
            sel_draft_drv,
            show_manager_metrics=True,
            key_prefix="draft_sandbox_indiv",
        )

    with d_sub_scorecard:
        draft_cycle_len = int(draft_cd.cycle_length_days)
        crew_map_sc = {
            v.vehicle_id: _get_vehicle_crew_size(v, result=draft_res)
            for v in draft_res.fleet
        }
        if (
            preview_locked_state is locked_state
            and preview_crew_map == crew_map_sc
            and preview_fleet_specs == draft_res.fleet
            and preview_cycle_len == draft_cycle_len
            and preview_draft_cd.week1_start == draft_cd.week1_start
            and bool(draft_use_rank_priority)
            == bool(draft_res.config.use_rank_priority_mode)
        ):
            scaled_sc = preview_scaled_targets
        else:
            scaled_sc = compute_crew_aware_scaled_targets(
                fleet=draft_res.fleet,
                drivers=draft_res.driver_profiles,
                veh_crew_sizes=crew_map_sc,
                locked_state=locked_state,
                num_days=draft_cycle_len,
                cycle_dates=draft_cd,
                ranking_snapshots=(
                    preview_snapshots
                    if (draft_res.config.use_rank_priority_mode and preview_snapshots)
                    else None
                ),
                use_rank_priority_mode=bool(
                    draft_res.config.use_rank_priority_mode and preview_snapshots
                ),
            )
        score_rows = []
        for d in draft_res.driver_profiles:
            locked_s = sum(
                1
                for t in range(active_freeze_cutoff)
                if is_worked_driver_lookup_entry(
                    draft_res.driver_lookup.get((d.name, t), ("OFF", "—"))
                )
            )
            rem_s = sum(
                1
                for t in range(active_freeze_cutoff, draft_cycle_len)
                if is_worked_driver_lookup_entry(
                    draft_res.driver_lookup.get((d.name, t), ("OFF", "—"))
                )
            )
            w1 = sum(
                1
                for t in range(min(7, draft_cycle_len))
                if is_worked_driver_lookup_entry(
                    draft_res.driver_lookup.get((d.name, t), ("OFF", "—"))
                )
            )
            w2 = sum(
                1
                for t in range(min(7, draft_cycle_len), draft_cycle_len)
                if is_worked_driver_lookup_entry(
                    draft_res.driver_lookup.get((d.name, t), ("OFF", "—"))
                )
            )
            tot = w1 + w2
            eff_t2wk, eff_tw1, eff_tw2 = scaled_sc.get(
                d.name, (int(d.target_2wk), int(d.target_w1), int(d.target_w2))
            )
            var_base = tot - int(d.target_2wk)
            var_scaled = tot - int(eff_t2wk)
            score_rows.append(
                {
                    "Driver Name": d.name,
                    "Shift Type": d.shift_type,
                    "Fill-In": "🔄 Yes"
                    if _is_driver_fill_in(d, result=draft_res)
                    else "No",
                    "Priority Boost ⭐": "⭐ Yes" if d.priority_boost else "No",
                    "Last 30d Shifts": d.last_30_days_shifts,
                    "Locked (< Cutoff)": locked_s,
                    "Remaining (>= Cutoff)": rem_s,
                    "W1 Target": f"{d.target_w1} (Eff: {eff_tw1})",
                    "W1 Draft": w1,
                    "W2 Target": f"{d.target_w2} (Eff: {eff_tw2})",
                    "W2 Draft": w2,
                    "Base 2-Wk Target": d.target_2wk,
                    "Scaled 2-Wk Target": eff_t2wk,
                    "2-Wk Draft Total": tot,
                    "Vs Scaled Target": var_scaled,
                    "Vs Base Target": var_base,
                    "Status": (
                        "✅ Exact Scaled Target"
                        if var_scaled == 0
                        else f"⚠️ {var_scaled:+d} vs Scaled ({var_base:+d} Base)"
                    ),
                }
            )
        st.dataframe(
            pd.DataFrame(score_rows),
            width="stretch",
            hide_index=True,
            height=620,
        )
