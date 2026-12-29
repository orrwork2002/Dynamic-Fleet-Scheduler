"""Manager-only `Driver Rankings & Priority` Streamlit UI tab (`A2`, `A3`, `A7`, `A9`).

Enforces fail-closed server-side `require_manager(auth_context)` on every loader and write
action, locks out all mutations when `db_read_error` is active, and prefixes all widget/session
keys with `ranking_` so `purge_manager_ranking_session_keys()` clears them on Manager logout
(`D-003`, `D-013`).
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import replace
from datetime import time
from decimal import Decimal, InvalidOperation
from typing import Any

import pandas as pd
import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from src.auth import (
    AuthContext,
    AuthorizationError,
    get_current_auth_context,
    require_manager,
)
from src.database import DatabaseConfigurationError
from src.history_store import run_async
from src.models import DriverProfile, normalize_driver_name
from src.performance_models import RankingSnapshotDTO
from src.ranking_engine import (
    BUILTIN_METRIC_ATTENDANCE_RELIABILITY,
    BUILTIN_METRIC_KEYS,
    DIRECTION_HIGHER_IS_BETTER,
    DIRECTION_LOWER_IS_BETTER,
    MAX_SCORECARD_WEIGHT,
    NORM_MODE_FLEET_MINMAX,
    NORM_MODE_PERCENT_0_100,
    TIER1_THRESHOLD_PRESETS,
    CsvStatsImportResult,
    DriverAttendanceSummary,
    DriverRankingSnapshot,
    DriverRankOverride,
    RankingMetricSpec,
    RankingPolicyConfig,
    evaluate_driver_rankings,
    export_ranking_stats_csv,
    format_metric_contribution_summary,
    get_default_ranking_metrics,
    parse_ranking_stats_csv,
)
from src.ranking_history_store import list_ranking_snapshots
from src.ranking_store import (
    SessionFactory,
    acknowledge_legacy_review,
    apply_driver_ranking_value_changes,
    bulk_upsert_driver_ranking_values,
    bulk_upsert_ranking_metrics,
    delete_driver_rank_override,
    delete_ranking_metric,
    list_ranking_metrics,
    load_rankings_bundle_db,
    needs_default_ranking_metrics_seed,
    seed_default_ranking_metrics,
    update_ranking_policy,
    upsert_driver_rank_override,
)
from src.scorecard_comparison import (
    ScorecardModeComparisonResult,
    ScorecardModeSwitchResult,
    StaleActivationComparisonError,
    activate_scorecard_ranking_inputs,
    compute_scorecard_mode_comparison,
    deactivate_scorecard_ranking_inputs,
)
from src.state_persistence import _persist_and_sync_state

logger = logging.getLogger(__name__)

_UNSET_AUTH_CONTEXT = object()
_DIRECTION_OPTIONS: list[str] = [DIRECTION_HIGHER_IS_BETTER, DIRECTION_LOWER_IS_BETTER]
_NORM_MODE_OPTIONS: list[str] = [NORM_MODE_FLEET_MINMAX, NORM_MODE_PERCENT_0_100]
_CUSTOM_METRIC_KEY_RE = re.compile(r"^[a-zA-Z0-9_]+$")
_METRICS_FLASH_INFO_KEY: str = "ranking_metrics_flash_info"
_SCORECARD_RESET_PENDING_KEY: str = "ranking_perf_reset_pending"
_SCORECARD_ACTIVATE_ACK_KEY: str = "ranking_perf_activate_ack"
_SCORECARD_ACTIVATE_FP_KEY: str = "ranking_perf_activate_fp"
_SCORECARD_ACTIVATE_ACK_RESET_PENDING_KEY: str = (
    "ranking_perf_activate_ack_reset_pending"
)
_SCORECARD_STALE_NOTICE_KEY: str = "ranking_perf_stale_notice"
_SNAPSHOT_HISTORY_DEFAULT_LIMIT: int = 50
_SCORECARD_SETTING_WIDGET_KEYS: tuple[str, ...] = (
    "ranking_perf_morning_start",
    "ranking_perf_midpoint_cutoff",
    "ranking_perf_afternoon_start",
    "ranking_perf_min_shifts",
    "ranking_perf_driving_target",
    "ranking_perf_short_shift_min",
    "ranking_perf_drive_weight",
    "ranking_perf_on_time_weight",
    "ranking_perf_speed_weight",
    "ranking_perf_target_weight",
    "ranking_perf_incomplete_weight",
)

_CONTRIBUTION_STATUS_LABELS: dict[str, str] = {
    "scored": "Scored",
    "imputed": "Imputed (Fleet Median)",
    "zero_spread": "Identical Values (Neutral 50)",
    "no_data": "No Data (Skipped)",
    "insufficient_samples": "Insufficient Samples (<2, Skipped)",
    "disabled": "Disabled",
    "excluded_tier_gate": "Tier Priority Gate (Excluded)",
}

__all__ = [
    "_acknowledge_legacy_review_action",
    "_activate_scorecard_mode_action",
    "_build_driver_matrix_df",
    "_build_performance_breakdown_df",
    "_build_ranking_snapshot_history_df",
    "_build_scorecard_comparison_df",
    "_build_shift_leaderboard_df",
    "_clamp_hard_min_wkly",
    "_clear_rank_override_action",
    "_deactivate_scorecard_mode_action",
    "_delete_ranking_metric_action",
    "_format_rank_preview",
    "_import_ranking_csv_action",
    "_load_ranking_snapshots_action",
    "_load_rankings_tab_bundle",
    "_load_scorecard_comparison_action",
    "_render_rankings_tab",
    "_reset_scorecard_policy_defaults_action",
    "_save_driver_matrix_action",
    "_save_rank_override_action",
    "_save_ranking_metrics_action",
    "_save_ranking_policy_action",
    "_save_scorecard_policy_action",
]


class _DegradedDatabaseError(RuntimeError):
    """Raised when write actions are attempted while `db_read_error` is active."""


def _require_rankings_manager(
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
) -> AuthContext:
    """Fails closed for `None`, Unauthenticated, and Driver callers."""
    if auth_context is _UNSET_AUTH_CONTEXT:
        resolved: AuthContext | None = get_current_auth_context()
    elif isinstance(auth_context, AuthContext):
        resolved = auth_context
    else:
        resolved = None
    if resolved is None:
        raise AuthorizationError(
            "Dispatch Manager authorization is required for Driver Rankings."
        )
    return require_manager(resolved)


def _ensure_not_db_degraded() -> None:
    if bool(st.session_state.get("db_read_error", False)):
        raise _DegradedDatabaseError(
            "Database is currently in read-only degraded mode. "
            "Ranking changes are disabled until connectivity is restored."
        )


def _apply_pending_scorecard_widget_reset() -> None:
    """Clears scorecard widget keys before widget instantiation after a successful reset."""
    if st.session_state.pop(_SCORECARD_RESET_PENDING_KEY, False):
        for widget_key in _SCORECARD_SETTING_WIDGET_KEYS:
            st.session_state.pop(widget_key, None)


def _sync_scorecard_activation_consent_state(current_fingerprint: str) -> bool:
    """Resets activation consent strictly pre-widget on reset flag or fingerprint change.

    Returns True iff previously checked consent was invalidated by a fingerprint change.
    """
    reset_pending = bool(
        st.session_state.pop(_SCORECARD_ACTIVATE_ACK_RESET_PENDING_KEY, False)
    )
    prior_fp = st.session_state.get(_SCORECARD_ACTIVATE_FP_KEY)
    prior_ack = bool(st.session_state.get(_SCORECARD_ACTIVATE_ACK_KEY, False))
    fp_changed = prior_fp is not None and str(prior_fp) != current_fingerprint
    if reset_pending or fp_changed:
        st.session_state.pop(_SCORECARD_ACTIVATE_ACK_KEY, None)
    st.session_state[_SCORECARD_ACTIVATE_FP_KEY] = current_fingerprint
    return bool(fp_changed and prior_ack and not reset_pending)


def _coerce_naive_time_input(raw_value: object, field_name: str) -> time:
    """Validates a local PT `datetime.time` value from UI input before policy construction."""
    if not isinstance(raw_value, time):
        raise TypeError(f"{field_name} must be a valid local time (HH:MM).")
    if raw_value.tzinfo is not None:
        raise ValueError(f"{field_name} must be a naive local PT time without tzinfo.")
    return raw_value


def _coerce_positive_int_input(raw_value: object, field_name: str) -> int:
    """Validates an integer UI input cleanly (rejecting bools, NaNs, and fractions)."""
    if raw_value is None or isinstance(raw_value, bool):
        raise ValueError(f"{field_name} must be a whole number >= 1.")
    if isinstance(raw_value, int):
        return raw_value
    if isinstance(raw_value, float):
        if not math.isfinite(raw_value) or not raw_value.is_integer():
            raise ValueError(f"{field_name} must be a finite whole number >= 1.")
        return int(raw_value)
    try:
        parsed = float(str(raw_value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a whole number >= 1.") from exc
    if not math.isfinite(parsed) or not parsed.is_integer():
        raise ValueError(f"{field_name} must be a finite whole number >= 1.")
    return int(parsed)


def _coerce_scorecard_weight_input(raw_value: object, field_name: str) -> Decimal:
    """Converts a UI weight input to `Decimal` before `RankingPolicyConfig` validation."""
    if isinstance(raw_value, bool):
        raise TypeError(f"{field_name} must be a finite number, got bool.")
    if isinstance(raw_value, Decimal):
        return raw_value
    if isinstance(raw_value, int):
        return Decimal(raw_value)
    if isinstance(raw_value, float):
        if not math.isfinite(raw_value):
            raise ValueError(f"{field_name} must be finite, got {raw_value!r}.")
        return Decimal(str(raw_value))
    if isinstance(raw_value, str):
        try:
            return Decimal(raw_value.strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(
                f"{field_name} must be a valid decimal number, got {raw_value!r}."
            ) from exc
    raise TypeError(
        f"{field_name} must be a finite number, got {type(raw_value).__name__}."
    )


def _clamp_hard_min_wkly(raw_hard_min: object, min_wkly: int) -> int:
    """Clamps `hard_min_wkly` strictly into `[0, max(0, min_wkly)]`."""
    safe_min = max(0, int(min_wkly))
    if raw_hard_min is None or isinstance(raw_hard_min, bool):
        return max(0, min(2, safe_min))
    try:
        numeric = float(str(raw_hard_min))
    except (TypeError, ValueError):
        return max(0, min(2, safe_min))
    if not math.isfinite(numeric):
        return max(0, min(2, safe_min))
    return max(0, min(round(numeric), safe_min))


def _ranking_rerun_cache_key(
    drivers: Sequence[DriverProfile],
    auth_context: AuthContext,
) -> tuple[Any, ...]:
    """Builds a fingerprint key for sharing preview snapshots across tabs within one `app.py` rerun."""
    return (
        auth_context.role,
        auth_context.manager_email,
        tuple(
            (
                d.name,
                d.shift_type,
                d.status,
                int(d.min_wkly),
                int(d.max_wkly),
                int(d.hard_min_wkly),
                int(d.avail_days_per_wk),
                tuple(sorted(d.available_weekdays)),
                bool(d.is_fill_in),
            )
            for d in drivers
        ),
    )


def _clear_ranking_rerun_memo() -> None:
    """Clears the current rerun's preview memo after any ranking mutation."""
    memo = st.session_state.get("_ranking_rerun_memo")
    if isinstance(memo, dict):
        memo.clear()


def _load_rankings_tab_bundle(
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
    db_degraded: bool = False,
) -> tuple[
    RankingPolicyConfig,
    list[RankingMetricSpec],
    dict[tuple[str, str], float],
    list[DriverRankOverride],
    dict[str, DriverAttendanceSummary],
    dict[str, DriverRankingSnapshot],
]:
    """Loads persisted ranking inputs and computes live per-shift snapshots in one DB session."""
    ctx = _require_rankings_manager(auth_context)
    if db_degraded:
        policy = RankingPolicyConfig()
        metrics = get_default_ranking_metrics()
        custom_values: dict[tuple[str, str], float] = {}
        overrides: list[DriverRankOverride] = []
        attendance: dict[str, DriverAttendanceSummary] = {}
        snapshots = evaluate_driver_rankings(
            drivers,
            policy=policy,
            metrics=metrics,
            attendance_by_driver=attendance,
            custom_values=custom_values,
            overrides=overrides,
        )
        return policy, metrics, custom_values, overrides, attendance, snapshots

    return run_async(
        load_rankings_bundle_db(
            drivers,
            auth_context=ctx,
            seed_defaults=False,
            session_factory=session_factory,
        )
    )


def _ensure_default_metrics_seeded_for_write(
    ctx: AuthContext,
    *,
    session_factory: SessionFactory | None = None,
) -> None:
    """Seeds/upgrades default ranking metrics only on explicit writes against empty or untouched 50/25/25 DBs."""
    existing = run_async(
        list_ranking_metrics(
            auth_context=ctx,
            seed_defaults=False,
            session_factory=session_factory,
        )
    )
    if needs_default_ranking_metrics_seed(existing):
        run_async(
            seed_default_ranking_metrics(
                auth_context=ctx,
                session_factory=session_factory,
            )
        )


def _save_ranking_policy_action(
    policy: RankingPolicyConfig,
    *,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
) -> RankingPolicyConfig:
    ctx = _require_rankings_manager(auth_context)
    _ensure_not_db_degraded()
    validated = replace(policy)
    saved_policy = run_async(
        update_ranking_policy(
            validated, auth_context=ctx, session_factory=session_factory
        )
    )
    _clear_ranking_rerun_memo()
    return saved_policy


def _save_scorecard_policy_action(
    current_policy: RankingPolicyConfig,
    *,
    morning_shift_start_time: object,
    shift_midpoint_cutoff_time: object,
    afternoon_shift_start_time: object,
    min_performance_shifts: object,
    driving_target_minutes: object,
    short_shift_display_minutes: object,
    scorecard_drive_weight: object,
    scorecard_on_time_weight: object,
    scorecard_speed_weight: object,
    scorecard_target_weight: object,
    scorecard_incomplete_weight: object,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
) -> RankingPolicyConfig:
    """Validates and persists the 11 D-014 scorecard settings while preserving all legacy fields and mode."""
    ctx = _require_rankings_manager(auth_context)
    _ensure_not_db_degraded()
    updated_policy = replace(
        current_policy,
        morning_shift_start_time=_coerce_naive_time_input(
            morning_shift_start_time, "morning_shift_start_time"
        ),
        shift_midpoint_cutoff_time=_coerce_naive_time_input(
            shift_midpoint_cutoff_time, "shift_midpoint_cutoff_time"
        ),
        afternoon_shift_start_time=_coerce_naive_time_input(
            afternoon_shift_start_time, "afternoon_shift_start_time"
        ),
        min_performance_shifts=_coerce_positive_int_input(
            min_performance_shifts, "min_performance_shifts"
        ),
        driving_target_minutes=_coerce_positive_int_input(
            driving_target_minutes, "driving_target_minutes"
        ),
        short_shift_display_minutes=_coerce_positive_int_input(
            short_shift_display_minutes, "short_shift_display_minutes"
        ),
        scorecard_drive_weight=_coerce_scorecard_weight_input(
            scorecard_drive_weight, "scorecard_drive_weight"
        ),
        scorecard_on_time_weight=_coerce_scorecard_weight_input(
            scorecard_on_time_weight, "scorecard_on_time_weight"
        ),
        scorecard_speed_weight=_coerce_scorecard_weight_input(
            scorecard_speed_weight, "scorecard_speed_weight"
        ),
        scorecard_target_weight=_coerce_scorecard_weight_input(
            scorecard_target_weight, "scorecard_target_weight"
        ),
        scorecard_incomplete_weight=_coerce_scorecard_weight_input(
            scorecard_incomplete_weight, "scorecard_incomplete_weight"
        ),
    )
    saved_policy = run_async(
        update_ranking_policy(
            updated_policy, auth_context=ctx, session_factory=session_factory
        )
    )
    _clear_ranking_rerun_memo()
    return saved_policy


def _reset_scorecard_policy_defaults_action(
    current_policy: RankingPolicyConfig,
    *,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
) -> RankingPolicyConfig:
    """Resets only the 11 D-014 numerical/clock settings to defaults, preserving legacy fields and mode."""
    ctx = _require_rankings_manager(auth_context)
    _ensure_not_db_degraded()
    defaults = RankingPolicyConfig()
    reset_policy = replace(
        current_policy,
        driving_target_minutes=defaults.driving_target_minutes,
        min_performance_shifts=defaults.min_performance_shifts,
        morning_shift_start_time=defaults.morning_shift_start_time,
        afternoon_shift_start_time=defaults.afternoon_shift_start_time,
        shift_midpoint_cutoff_time=defaults.shift_midpoint_cutoff_time,
        short_shift_display_minutes=defaults.short_shift_display_minutes,
        scorecard_drive_weight=defaults.scorecard_drive_weight,
        scorecard_on_time_weight=defaults.scorecard_on_time_weight,
        scorecard_speed_weight=defaults.scorecard_speed_weight,
        scorecard_target_weight=defaults.scorecard_target_weight,
        scorecard_incomplete_weight=defaults.scorecard_incomplete_weight,
    )
    saved_policy = run_async(
        update_ranking_policy(
            reset_policy, auth_context=ctx, session_factory=session_factory
        )
    )
    _clear_ranking_rerun_memo()
    return saved_policy


def _load_scorecard_comparison_action(
    drivers: Sequence[DriverProfile],
    *,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
    db_degraded: bool = False,
) -> ScorecardModeComparisonResult | None:
    """Loads read-only shadow comparison (Legacy vs Scorecard) with fail-closed RBAC."""
    ctx = _require_rankings_manager(auth_context)
    if db_degraded:
        return None
    return run_async(
        compute_scorecard_mode_comparison(
            list(drivers),
            auth_context=ctx,
            session_factory=session_factory,
        )
    )


def _load_ranking_snapshots_action(
    *,
    limit: int = _SNAPSHOT_HISTORY_DEFAULT_LIMIT,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
    db_degraded: bool = False,
) -> list[RankingSnapshotDTO]:
    """Loads immutable ranking snapshot history read-only with fail-closed RBAC."""
    ctx = _require_rankings_manager(auth_context)
    if db_degraded:
        return []
    return run_async(
        list_ranking_snapshots(
            auth_context=ctx,
            limit=limit,
            session_factory=session_factory,
        )
    )


def _activate_scorecard_mode_action(
    drivers: Sequence[DriverProfile],
    *,
    reviewed_fingerprint: str,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
) -> ScorecardModeSwitchResult:
    """Atomically activates scorecard ranking inputs after verifying actor-bound consent."""
    ctx = _require_rankings_manager(auth_context)
    _ensure_not_db_degraded()
    result = run_async(
        activate_scorecard_ranking_inputs(
            list(drivers),
            reviewed_fingerprint=reviewed_fingerprint,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )
    if result.changed:
        _clear_ranking_rerun_memo()
    return result


def _deactivate_scorecard_mode_action(
    drivers: Sequence[DriverProfile] | None = None,
    *,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
) -> ScorecardModeSwitchResult:
    """Explicitly returns ranking mode to legacy while preserving D-014 settings and history."""
    ctx = _require_rankings_manager(auth_context)
    _ensure_not_db_degraded()
    result = run_async(
        deactivate_scorecard_ranking_inputs(
            auth_context=ctx,
            drivers=list(drivers) if drivers is not None else None,
            session_factory=session_factory,
        )
    )
    if result.changed:
        _clear_ranking_rerun_memo()
    return result


def _acknowledge_legacy_review_action(
    current_policy: RankingPolicyConfig | None = None,
    *,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
) -> RankingPolicyConfig:
    _ = current_policy
    ctx = _require_rankings_manager(auth_context)
    _ensure_not_db_degraded()
    saved_policy = run_async(
        acknowledge_legacy_review(auth_context=ctx, session_factory=session_factory)
    )
    _clear_ranking_rerun_memo()
    return saved_policy


def _save_ranking_metrics_action(
    specs: Iterable[RankingMetricSpec],
    *,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
) -> list[RankingMetricSpec]:
    ctx = _require_rankings_manager(auth_context)
    _ensure_not_db_degraded()
    saved = run_async(
        bulk_upsert_ranking_metrics(
            list(specs),
            auth_context=ctx,
            seed_defaults_if_needed=True,
            session_factory=session_factory,
        )
    )
    _clear_ranking_rerun_memo()
    return saved


def _delete_ranking_metric_action(
    metric_key: str,
    *,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
) -> bool:
    ctx = _require_rankings_manager(auth_context)
    _ensure_not_db_degraded()
    clean_key = str(metric_key or "").strip()
    if clean_key in BUILTIN_METRIC_KEYS:
        raise ValueError(f"Built-in ranking metric {clean_key!r} cannot be deleted.")
    _ensure_default_metrics_seeded_for_write(ctx, session_factory=session_factory)
    deleted = run_async(
        delete_ranking_metric(
            clean_key, auth_context=ctx, session_factory=session_factory
        )
    )
    _clear_ranking_rerun_memo()
    return deleted


def _build_driver_matrix_df(
    drivers: Sequence[DriverProfile],
    custom_metrics: Sequence[RankingMetricSpec],
    custom_values: Mapping[tuple[str, str], float],
) -> pd.DataFrame:
    """Builds the editable Driver Custom-Stat & Hard Floor matrix dataframe."""
    val_lookup = {
        (normalize_driver_name(drv).strip().lower(), key.strip()): float(val)
        for (drv, key), val in custom_values.items()
    }
    rows: list[dict[str, Any]] = []
    for drv in drivers:
        drv_norm_key = normalize_driver_name(drv.name).strip().lower()
        row: dict[str, Any] = {
            "Driver Name": drv.name,
            "Shift": drv.shift_type,
            "Avail Days": int(
                len(drv.available_weekdays)
                if drv.available_weekdays
                else max(0, int(drv.avail_days_per_wk))
            ),
            "Min Wkly": int(drv.min_wkly),
            "Max Wkly": int(drv.max_wkly),
            "Hard Floor": _clamp_hard_min_wkly(drv.hard_min_wkly, drv.min_wkly),
        }
        for metric in custom_metrics:
            row[metric.metric_key] = val_lookup.get((drv_norm_key, metric.metric_key))
        rows.append(row)
    return pd.DataFrame(rows)


def _save_driver_matrix_action(
    edited_df: pd.DataFrame,
    drivers: Sequence[DriverProfile],
    custom_metrics: Sequence[RankingMetricSpec],
    existing_custom_values: Mapping[tuple[str, str], float],
    *,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
    persist_drivers: bool = True,
) -> tuple[list[DriverProfile], dict[tuple[str, str], float]]:
    """Clamps Hard Floors and persists driver profiles + custom ranking metric values."""
    ctx = _require_rankings_manager(auth_context)
    _ensure_not_db_degraded()

    existing_lower = {
        (normalize_driver_name(drv).strip().lower(), key.strip()): (drv, float(val))
        for (drv, key), val in existing_custom_values.items()
    }
    driver_by_lower = {
        normalize_driver_name(d.name).strip().lower(): d for d in drivers
    }
    custom_keys = [m.metric_key for m in custom_metrics if not m.is_builtin]

    updated_drivers: list[DriverProfile] = [deepcopy(d) for d in drivers]
    updated_by_lower = {
        normalize_driver_name(d.name).strip().lower(): d for d in updated_drivers
    }
    drivers_changed = False

    upserts: dict[tuple[str, str], float] = {}
    deletes: list[tuple[str, str]] = []

    for _, row in edited_df.iterrows():
        raw_name = row.get("Driver Name")
        drv_name = normalize_driver_name(
            "" if raw_name is None else str(raw_name)
        ).strip()
        if not drv_name:
            continue
        drv_lower = drv_name.lower()
        orig_drv = driver_by_lower.get(drv_lower)
        if orig_drv is not None and "Hard Floor" in edited_df.columns:
            clamped_hard = _clamp_hard_min_wkly(
                row.get("Hard Floor"), orig_drv.min_wkly
            )
            target_drv = updated_by_lower[drv_lower]
            if clamped_hard != int(target_drv.hard_min_wkly):
                target_drv.hard_min_wkly = clamped_hard
                drivers_changed = True

        for metric_key in custom_keys:
            if metric_key not in edited_df.columns:
                continue
            raw_cell = row.get(metric_key)
            is_blank = raw_cell is None or (
                isinstance(raw_cell, float) and math.isnan(raw_cell)
            )
            if not is_blank and isinstance(raw_cell, str) and not raw_cell.strip():
                is_blank = True
            if is_blank:
                if (drv_lower, metric_key) in existing_lower:
                    deletes.append((drv_name, metric_key))
                continue
            if isinstance(raw_cell, bool):
                raise TypeError(
                    f"Metric '{metric_key}' for driver '{drv_name}' must be a finite number."
                )
            try:
                num_val = float(raw_cell)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Invalid numeric value {raw_cell!r} for driver '{drv_name}', "
                    f"metric '{metric_key}'."
                ) from exc
            if not math.isfinite(num_val):
                raise ValueError(
                    f"Non-finite numeric value {raw_cell!r} for driver '{drv_name}', "
                    f"metric '{metric_key}'."
                )
            upserts[(drv_name, metric_key)] = num_val

    persisted_values: dict[tuple[str, str], float] = {}
    if upserts:
        _ensure_default_metrics_seeded_for_write(ctx, session_factory=session_factory)
    if persist_drivers and drivers_changed:
        # Commit Hard Floor roster edits and custom metric upserts/deletes in one transaction
        _persist_and_sync_state(
            re_solve=False,
            driver_updates=updated_drivers,
            ranking_value_upserts=upserts or None,
            ranking_value_deletes=deletes or None,
            auth_context=ctx,
            session_factory=session_factory,
        )
        persisted_values = dict(upserts)
        _clear_ranking_rerun_memo()
    elif upserts or deletes:
        persisted_values = run_async(
            apply_driver_ranking_value_changes(
                upserts, deletes, auth_context=ctx, session_factory=session_factory
            )
        )
        _clear_ranking_rerun_memo()

    return updated_drivers, persisted_values


def _import_ranking_csv_action(
    raw_csv: str | bytes,
    *,
    custom_metrics: Sequence[RankingMetricSpec],
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
) -> CsvStatsImportResult:
    """Safely parses and atomically persists custom driver ranking values from CSV."""
    ctx = _require_rankings_manager(auth_context)
    _ensure_not_db_degraded()
    allowed_keys = [m.metric_key for m in custom_metrics if not m.is_builtin]
    if not allowed_keys:
        raise ValueError(
            "Add at least one custom ranking metric before importing a CSV file."
        )
    parsed = parse_ranking_stats_csv(raw_csv, allowed_metric_keys=allowed_keys)
    if parsed.values:
        _ensure_default_metrics_seeded_for_write(ctx, session_factory=session_factory)
        run_async(
            bulk_upsert_driver_ranking_values(
                parsed.values,
                auth_context=ctx,
                session_factory=session_factory,
            )
        )
        _clear_ranking_rerun_memo()
    return parsed


def _save_rank_override_action(
    driver_name: str,
    manual_rank: int,
    override_reason: str,
    *,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
) -> DriverRankOverride:
    ctx = _require_rankings_manager(auth_context)
    _ensure_not_db_degraded()
    clean_reason = str(override_reason or "").strip()
    if not clean_reason:
        raise ValueError(
            "A non-empty override reason is required to pin a driver's shift rank."
        )
    saved = run_async(
        upsert_driver_rank_override(
            driver_name,
            int(manual_rank),
            clean_reason,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )
    _clear_ranking_rerun_memo()
    return saved


def _clear_rank_override_action(
    driver_name: str,
    *,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
) -> bool:
    ctx = _require_rankings_manager(auth_context)
    _ensure_not_db_degraded()
    cleared = run_async(
        delete_driver_rank_override(
            driver_name,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )
    _clear_ranking_rerun_memo()
    return cleared


def _format_rank_preview(
    snap: DriverRankingSnapshot | None,
) -> tuple[str, str, str, str]:
    """Formats read-only `(Shift Rank, Tier, Performance Score, Eff Min–Max)` preview strings."""
    if snap is None:
        return ("—", "—", "—", "—")
    pin_suffix = " 📌" if snap.is_manually_overridden else ""
    grace_suffix = " (Grace)" if snap.in_grace_period else ""
    return (
        f"#{snap.final_shift_rank}{pin_suffix}",
        f"Tier {snap.tier}{grace_suffix}",
        f"{snap.performance_score:.1f}",
        f"{snap.eff_min_wkly}–{snap.eff_max_wkly}",
    )


def _format_tier_label(snap: DriverRankingSnapshot) -> str:
    if snap.tier == 1 and snap.in_grace_period:
        return "Tier 1 (Grace)"
    if snap.tier == 1:
        return "Tier 1"
    return "Tier 2"


def _build_shift_leaderboard_df(
    snapshots: Mapping[str, DriverRankingSnapshot],
    shift_type: str,
) -> pd.DataFrame:
    """Formats sorted per-shift hierarchical leaderboard rows for Morning or Afternoon."""
    shift_snaps = sorted(
        (s for s in snapshots.values() if s.shift_type == shift_type),
        key=lambda s: (s.final_shift_rank, s.driver_name.lower()),
    )
    rows: list[dict[str, Any]] = []
    for snap in shift_snaps:
        override_badge = (
            f"📌 #{snap.manual_rank}: {snap.override_reason}"
            if snap.is_manually_overridden
            else ""
        )
        rows.append(
            {
                "Final Rank": int(snap.final_shift_rank),
                "Computed Rank": int(snap.computed_shift_rank),
                "Driver": snap.driver_name,
                "Tier": _format_tier_label(snap),
                "Reliability %": f"{snap.attendance_reliability_pct:.1f}%",
                "Performance Score": round(float(snap.performance_score), 2),
                "Weighted Breakdown": format_metric_contribution_summary(snap),
                "Eff Sched": int(snap.effective_scheduled_shifts),
                "Eff Min–Max": f"{snap.eff_min_wkly}–{snap.eff_max_wkly}",
                "Hard Floor": int(snap.hard_min_wkly),
                "Override": override_badge,
            }
        )
    return pd.DataFrame(rows)


def _build_performance_breakdown_df(
    snapshots: Mapping[str, DriverRankingSnapshot],
    shift_type: str,
) -> pd.DataFrame:
    """Builds a detailed per-driver weighted metric contribution table for one shift."""
    shift_snaps = sorted(
        (s for s in snapshots.values() if s.shift_type == shift_type),
        key=lambda s: (s.final_shift_rank, s.driver_name.lower()),
    )
    rows: list[dict[str, Any]] = []
    for snap in shift_snaps:
        tier_label = _format_tier_label(snap)
        for contrib in snap.metric_contributions:
            raw_display = (
                "— (Imputed)"
                if contrib.raw_value is None and contrib.was_imputed
                else ("—" if contrib.raw_value is None else f"{contrib.raw_value:.2f}")
            )
            norm_display = (
                f"{contrib.normalized_score:.1f}"
                if contrib.status
                in ("scored", "imputed", "zero_spread", "excluded_tier_gate")
                else "—"
            )
            rows.append(
                {
                    "Final Rank": int(snap.final_shift_rank),
                    "Driver": snap.driver_name,
                    "Tier": tier_label,
                    "Performance Score": round(float(snap.performance_score), 2),
                    "Metric": contrib.display_name,
                    "Direction": (
                        "Lower is better"
                        if contrib.direction == DIRECTION_LOWER_IS_BETTER
                        else "Higher is better"
                    ),
                    "Normalization": contrib.normalization_mode,
                    "Raw Value": raw_display,
                    "Normalized (0–100)": norm_display,
                    "Effective Weight %": f"{contrib.effective_weight_share * 100.0:.1f}%",
                    "Weighted Points": round(float(contrib.weighted_points), 2),
                    "Status": _CONTRIBUTION_STATUS_LABELS.get(
                        contrib.status, contrib.status
                    ),
                }
            )
    return pd.DataFrame(rows)


def _build_scorecard_comparison_df(
    comparison: ScorecardModeComparisonResult,
) -> pd.DataFrame:
    """Formats side-by-side Legacy vs Scorecard shadow comparison rows for manager review."""
    rows: list[dict[str, Any]] = []
    for row in comparison.driver_rows:
        tier_label = (
            f"Tier {row.tier} (Grace)"
            if row.tier == 1 and row.in_grace_period
            else f"Tier {row.tier}"
        )
        rank_delta_str = (
            f"+{row.rank_delta}"
            if row.rank_delta > 0
            else ("0" if row.rank_delta == 0 else str(row.rank_delta))
        )
        skipped_str = (
            ", ".join(f"{k}: {reason}" for k, reason in row.scorecard_skipped_metrics)
            if row.scorecard_skipped_metrics
            else "—"
        )
        rows.append(
            {
                "Shift": row.shift_type,
                "Driver": row.driver_name,
                "Tier": tier_label,
                "Legacy Rank": int(row.legacy_final_shift_rank),
                "Scorecard Rank": int(row.scorecard_final_shift_rank),
                "Rank Delta": rank_delta_str,
                "Legacy Score": round(float(row.legacy_performance_score), 2),
                "Scorecard Score": round(float(row.scorecard_performance_score), 2),
                "Score Delta": round(float(row.score_delta), 2),
                "Legacy Contributions": row.legacy_summary,
                "Scorecard Contributions": row.scorecard_summary,
                "Skipped Metrics": skipped_str,
                "Attribution": row.attribution_summary,
            }
        )
    return pd.DataFrame(rows)


def _format_snapshot_summary(snap: RankingSnapshotDTO) -> str:
    """Builds a concise, sanitized summary string for one immutable ranking snapshot."""
    summary = snap.input_summary_payload
    parts: list[str] = []
    t1 = summary.get("tier1_driver_count")
    t2 = summary.get("tier2_driver_count")
    if t1 is not None and t2 is not None:
        parts.append(f"T1: {t1}, T2: {t2}")
    moved = summary.get("moved_driver_count")
    if moved is not None:
        parts.append(f"Moved: {moved}")
    insuff = summary.get("insufficient_data_driver_count")
    if insuff:
        parts.append(f"Insuff. Data: {insuff}")
    return "; ".join(parts) if parts else f"{len(snap.driver_entries)} driver(s)"


def _build_ranking_snapshot_history_df(
    snapshots: Sequence[RankingSnapshotDTO],
) -> pd.DataFrame:
    """Formats immutable ranking snapshot history rows newest-first (read-only)."""
    rows: list[dict[str, Any]] = []
    for snap in snapshots:
        rows.append(
            {
                "Event ID": snap.event_id,
                "Cause": snap.cause,
                "Actor": snap.actor,
                "Created (UTC)": snap.created_at_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
                "Ranking Mode": snap.mode,
                "Window": (
                    f"{snap.window.start_date.isoformat()} -> "
                    f"{snap.window.end_date.isoformat()}"
                ),
                "Import Batch ID": (
                    str(snap.source_import_batch_id)
                    if snap.source_import_batch_id is not None
                    else "—"
                ),
                "Drivers": len(snap.driver_entries),
                "Summary": _format_snapshot_summary(snap),
            }
        )
    return pd.DataFrame(rows)


def _render_rankings_tab(
    *,
    auth_context: AuthContext | None | object = _UNSET_AUTH_CONTEXT,
    session_factory: SessionFactory | None = None,
) -> None:
    """Renders the Manager-only `🏆 Driver Rankings & Priority` tab."""
    try:
        ctx = _require_rankings_manager(auth_context)
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to view or manage Driver Rankings."
        )
        return

    db_degraded = bool(st.session_state.get("db_read_error", False))
    if db_degraded:
        st.warning(
            "Database connection is currently degraded. Ranking edits, CSV imports, and "
            "manual overrides are temporarily disabled."
        )

    drivers: list[DriverProfile] = list(st.session_state.get("drivers") or [])
    st.subheader("🏆 Driver Rankings & Priority")
    st.caption(
        "Manager-only hierarchical ranking model: **Stage 1 (Attendance Priority)** assigns "
        "Tier 1 vs. Tier 2 scheduling priority groups (all Tier 1 drivers outrank Tier 2 unless "
        "manually overridden) and scales Tier 2 bounds above Hard Floors; **Stage 2 (Performance "
        "Score)** ranks drivers within each tier using weighted productivity, punctuality, "
        "speeding, and custom metrics (attendance reliability is excluded from Performance Score "
        "and used only as the tier gate and exact-score tie-breaker). Ranking scores and override "
        "notes are never exposed to drivers or `.ics` exports."
    )

    try:
        policy, metrics, custom_values, overrides, _attendance, snapshots = (
            _load_rankings_tab_bundle(
                drivers,
                auth_context=ctx,
                session_factory=session_factory,
                db_degraded=db_degraded,
            )
        )
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to view or manage Driver Rankings."
        )
        return
    except (
        SQLAlchemyError,
        DatabaseConfigurationError,
        OSError,
        TimeoutError,
        RuntimeError,
        ValueError,
    ):
        logger.exception("Failed to load ranking data for Rankings tab.")
        st.error(
            "Unable to load driver ranking settings from PostgreSQL right now. "
            "Please try again shortly."
        )
        return

    # ------------------------------------------------------------------
    # 1. D-013c Legacy Reclassification Banner
    # ------------------------------------------------------------------
    if not policy.legacy_review_acknowledged:
        b_col1, b_col2 = st.columns([3.2, 1.0])
        with b_col1:
            st.warning(
                "Review Legacy Attendance Records (`D-013c`): Pre-migration call-outs and "
                "tardies default to unexcused (`is_excused=False`). Review and reclassify any "
                "excused absences in the **📊 Call-Out & Reliability Stats** tab before relying "
                "on Tier 2 reliability bounds."
            )
        with b_col2:
            if st.button(
                "✅ Acknowledge Legacy Review",
                key="ranking_btn_ack_legacy",
                width="stretch",
                disabled=db_degraded,
            ):
                try:
                    _acknowledge_legacy_review_action(
                        policy, auth_context=ctx, session_factory=session_factory
                    )
                    st.success("Legacy attendance review acknowledged.")
                    st.rerun()
                except (AuthorizationError, ValueError, RuntimeError) as exc:
                    st.error(str(exc))
                except (
                    SQLAlchemyError,
                    DatabaseConfigurationError,
                    OSError,
                    TimeoutError,
                ):
                    logger.exception("Failed to acknowledge legacy ranking review.")
                    st.error("Unable to save acknowledgement right now.")

    # ------------------------------------------------------------------
    # 2. Stage 1 — Attendance Priority & Two-Tier Reliability Gate
    # ------------------------------------------------------------------
    st.markdown("### 1. Attendance Priority & Two-Tier Reliability Gate")
    st.caption(
        "Controls primary scheduling priority groups: drivers meeting the Tier 1 threshold "
        "(or inside the new-driver grace period) automatically outrank Tier 2 drivers unless "
        "manually pinned. Attendance reliability also breaks exact Performance Score ties."
    )
    p_c1, p_c2, p_c3, p_c4, p_c5, p_c6 = st.columns([1.0, 1.15, 1.0, 0.9, 0.85, 0.85])
    with p_c1:
        policy_enabled = bool(
            st.checkbox(
                "Enable Ranking Policy",
                value=bool(policy.enabled),
                key="ranking_policy_enabled",
                help=(
                    "When OFF, solves use Legacy Fair-Share even if the sidebar "
                    "Rank-Prioritized toggle is ON (`D-013c`)."
                ),
            )
        )
    preset_labels = [f"{int(p)}%" for p in TIER1_THRESHOLD_PRESETS]
    default_preset_idx = (
        preset_labels.index(f"{int(policy.tier1_reliability_threshold)}%")
        if f"{int(policy.tier1_reliability_threshold)}%" in preset_labels
        else 1
    )
    with p_c2:
        preset_choice = st.radio(
            "Tier 1 Threshold Preset:",
            options=preset_labels,
            index=default_preset_idx,
            horizontal=True,
            key="ranking_tier1_preset",
        )
    preset_value = float(str(preset_choice).rstrip("%"))
    with p_c3:
        tier2_floor = float(
            st.number_input(
                "Tier 2 Floor Reliability %",
                min_value=0.0,
                max_value=99.9,
                value=float(policy.tier2_floor_reliability_pct),
                step=5.0,
                key="ranking_tier2_floor",
            )
        )
    with p_c4:
        min_grace_shifts = int(
            st.number_input(
                "Grace Period Shifts",
                min_value=0,
                max_value=60,
                value=int(policy.min_scheduled_shifts_for_tier2),
                step=1,
                key="ranking_min_grace_shifts",
            )
        )
    with p_c5:
        tardy_weight = float(
            st.number_input(
                "Tardy Penalty Weight",
                min_value=0.0,
                max_value=5.0,
                value=float(policy.tardy_weight),
                step=0.1,
                key="ranking_tardy_weight",
            )
        )
    with p_c6:
        lookback_days = int(
            st.number_input(
                "Lookback Days",
                min_value=1,
                max_value=365,
                value=int(policy.lookback_days),
                step=5,
                key="ranking_lookback_days",
            )
        )

    if st.button(
        "💾 Save Reliability Policy",
        type="primary",
        key="ranking_btn_save_policy",
        disabled=db_degraded,
    ):
        try:
            new_policy = replace(
                policy,
                enabled=policy_enabled,
                tier1_reliability_threshold=preset_value,
                tier2_floor_reliability_pct=tier2_floor,
                tardy_weight=tardy_weight,
                lookback_days=lookback_days,
                min_scheduled_shifts_for_tier2=min_grace_shifts,
            )
            _save_ranking_policy_action(
                new_policy, auth_context=ctx, session_factory=session_factory
            )
            st.success("Saved Two-Tier reliability policy to PostgreSQL.")
            st.rerun()
        except (AuthorizationError, ValueError, RuntimeError) as exc:
            st.error(f"Could not save reliability policy: {exc}")
        except (SQLAlchemyError, DatabaseConfigurationError, OSError, TimeoutError):
            logger.exception("Failed to save ranking policy.")
            st.error("Unable to save reliability policy right now.")

    st.divider()

    # ------------------------------------------------------------------
    # 2b. Performance Scorecard Settings (`D-014` 11 Preserved Config Controls)
    # ------------------------------------------------------------------
    _apply_pending_scorecard_widget_reset()
    st.markdown("### Performance Scorecard Settings")
    active_input_mode = (
        "Scorecard Inputs" if policy.use_scorecard_ranking_inputs else "Legacy Metrics"
    )
    st.caption(
        f"Current within-tier ranking source: **{active_input_mode}** (mode switching requires "
        "a reviewed comparison). Configure the 11 Samsara scorecard clock boundaries (PT, strict "
        "`Morning < Midpoint < Afternoon`), sample/duration thresholds, and scorecard weights "
        "(`Numeric(7, 4)`, legacy `available_days_per_wk` is never used). Saving or resetting "
        "here preserves all legacy Attendance Priority settings, custom metrics, driver stats, "
        "Hard Floors, and manual rank overrides."
    )

    sc_clk1, sc_clk2, sc_clk3 = st.columns(3)
    with sc_clk1:
        sc_morning_start = st.time_input(
            "Morning Shift Start (PT)",
            value=policy.morning_shift_start_time,
            step=60,
            key="ranking_perf_morning_start",
        )
    with sc_clk2:
        sc_midpoint_cutoff = st.time_input(
            "Shift Midpoint Cutoff (PT)",
            value=policy.shift_midpoint_cutoff_time,
            step=60,
            key="ranking_perf_midpoint_cutoff",
        )
    with sc_clk3:
        sc_afternoon_start = st.time_input(
            "Afternoon Shift Start (PT)",
            value=policy.afternoon_shift_start_time,
            step=60,
            key="ranking_perf_afternoon_start",
        )

    sc_thr1, sc_thr2, sc_thr3 = st.columns(3)
    with sc_thr1:
        sc_min_shifts = st.number_input(
            "Min Performance Shifts",
            min_value=1,
            value=int(policy.min_performance_shifts),
            step=1,
            key="ranking_perf_min_shifts",
        )
    with sc_thr2:
        sc_driving_target = st.number_input(
            "Driving Target (min)",
            min_value=1,
            value=int(policy.driving_target_minutes),
            step=15,
            key="ranking_perf_driving_target",
        )
    with sc_thr3:
        sc_short_shift_min = st.number_input(
            "Short Shift Threshold (min)",
            min_value=1,
            value=int(policy.short_shift_display_minutes),
            step=15,
            key="ranking_perf_short_shift_min",
        )

    sc_w1, sc_w2, sc_w3, sc_w4, sc_w5 = st.columns(5)
    with sc_w1:
        sc_drive_w = st.number_input(
            "Credited Drive Weight",
            min_value=0.0,
            max_value=float(MAX_SCORECARD_WEIGHT),
            value=float(policy.scorecard_drive_weight),
            step=5.0,
            format="%.4f",
            key="ranking_perf_drive_weight",
        )
    with sc_w2:
        sc_on_time_w = st.number_input(
            "On-Time Arrival Weight",
            min_value=0.0,
            max_value=float(MAX_SCORECARD_WEIGHT),
            value=float(policy.scorecard_on_time_weight),
            step=5.0,
            format="%.4f",
            key="ranking_perf_on_time_weight",
        )
    with sc_w3:
        sc_speed_w = st.number_input(
            "Pooled Speeding Weight",
            min_value=0.0,
            max_value=float(MAX_SCORECARD_WEIGHT),
            value=float(policy.scorecard_speed_weight),
            step=5.0,
            format="%.4f",
            key="ranking_perf_speed_weight",
        )
    with sc_w4:
        sc_target_w = st.number_input(
            "Target Attainment Weight",
            min_value=0.0,
            max_value=float(MAX_SCORECARD_WEIGHT),
            value=float(policy.scorecard_target_weight),
            step=5.0,
            format="%.4f",
            key="ranking_perf_target_weight",
        )
    with sc_w5:
        sc_incomplete_w = st.number_input(
            "Short/Incomplete Weight",
            min_value=0.0,
            max_value=float(MAX_SCORECARD_WEIGHT),
            value=float(policy.scorecard_incomplete_weight),
            step=5.0,
            format="%.4f",
            key="ranking_perf_incomplete_weight",
        )

    sc_btn1, sc_btn2 = st.columns([1.2, 1.2])
    with sc_btn1:
        if st.button(
            "💾 Save Scorecard Settings",
            type="primary",
            key="ranking_btn_save_perf_settings",
            disabled=db_degraded,
        ):
            try:
                _save_scorecard_policy_action(
                    policy,
                    morning_shift_start_time=sc_morning_start,
                    shift_midpoint_cutoff_time=sc_midpoint_cutoff,
                    afternoon_shift_start_time=sc_afternoon_start,
                    min_performance_shifts=sc_min_shifts,
                    driving_target_minutes=sc_driving_target,
                    short_shift_display_minutes=sc_short_shift_min,
                    scorecard_drive_weight=sc_drive_w,
                    scorecard_on_time_weight=sc_on_time_w,
                    scorecard_speed_weight=sc_speed_w,
                    scorecard_target_weight=sc_target_w,
                    scorecard_incomplete_weight=sc_incomplete_w,
                    auth_context=ctx,
                    session_factory=session_factory,
                )
                st.success("Saved performance scorecard settings to PostgreSQL.")
                st.rerun()
            except (
                AuthorizationError,
                TypeError,
                ValueError,
                _DegradedDatabaseError,
            ) as exc:
                st.error(f"Could not save scorecard settings: {exc}")
            except (
                SQLAlchemyError,
                DatabaseConfigurationError,
                OSError,
                TimeoutError,
                RuntimeError,
            ):
                logger.exception("Failed to save performance scorecard settings.")
                st.error("Unable to save scorecard settings right now.")
    with sc_btn2:
        if st.button(
            "↩️ Reset Scorecard Defaults",
            key="ranking_btn_reset_perf_defaults",
            disabled=db_degraded,
        ):
            try:
                _reset_scorecard_policy_defaults_action(
                    policy, auth_context=ctx, session_factory=session_factory
                )
                st.session_state[_SCORECARD_RESET_PENDING_KEY] = True
                st.success("Reset performance scorecard settings to defaults.")
                st.rerun()
            except (
                AuthorizationError,
                TypeError,
                ValueError,
                _DegradedDatabaseError,
            ) as exc:
                st.error(f"Could not reset scorecard settings: {exc}")
            except (
                SQLAlchemyError,
                DatabaseConfigurationError,
                OSError,
                TimeoutError,
                RuntimeError,
            ):
                logger.exception("Failed to reset performance scorecard settings.")
                st.error("Unable to reset scorecard settings right now.")

    st.divider()

    # ------------------------------------------------------------------
    # 3. Stage 2 — Performance Scoring Metrics (Within-Tier Weights)
    # ------------------------------------------------------------------
    st.markdown("### 2. Performance Scoring Metrics (Within-Tier Weights)")
    st.caption(
        "Active metrics below compute each driver's **Performance Score (0–100)** to rank "
        "drivers within their Attendance Tier. `attendance_reliability_pct` is automatically "
        "excluded from Performance Score because it governs Tier 1/Tier 2 priority and "
        "tie-breaking. Built-in metrics cannot be deleted; add or configure custom metrics "
        "(e.g., `shifts_finished_early`, `speed_percentage`, `safety_score`) as needed."
    )
    metrics_flash_info = st.session_state.pop(_METRICS_FLASH_INFO_KEY, None)
    if isinstance(metrics_flash_info, str) and metrics_flash_info.strip():
        st.info(metrics_flash_info)
    metric_rows = [
        {
            "Metric Key": m.metric_key,
            "Display Name": m.display_name,
            "Role": (
                "Tier Gate (Excluded)"
                if m.metric_key == BUILTIN_METRIC_ATTENDANCE_RELIABILITY
                else (
                    "Performance Metric"
                    if (m.is_active and m.weight > 0.0)
                    else "Disabled"
                )
            ),
            "Built-In": bool(m.is_builtin),
            "Active": bool(m.is_active),
            "Weight": float(m.weight),
            "Direction": m.direction,
            "Normalization": m.normalization_mode,
            "Order": int(m.display_order),
        }
        for m in metrics
    ]
    edited_metrics_df = st.data_editor(
        pd.DataFrame(metric_rows),
        width="stretch",
        hide_index=True,
        disabled=["Metric Key", "Role", "Built-In"],
        column_config={
            "Direction": st.column_config.SelectboxColumn(
                "Direction", options=_DIRECTION_OPTIONS, required=True
            ),
            "Normalization": st.column_config.SelectboxColumn(
                "Normalization", options=_NORM_MODE_OPTIONS, required=True
            ),
            "Weight": st.column_config.NumberColumn(
                "Weight", min_value=0.0, step=5.0, required=True
            ),
            "Order": st.column_config.NumberColumn(
                "Order", min_value=0, step=1, required=True
            ),
        },
        key="ranking_metrics_editor",
    )
    if st.button(
        "💾 Save Metric Definitions",
        key="ranking_btn_save_metrics",
        disabled=db_degraded,
    ):
        try:
            updated_specs: list[RankingMetricSpec] = []
            att_gate_normalized = False
            for _, mrow in edited_metrics_df.iterrows():
                raw_key = mrow["Metric Key"]
                m_key = "" if pd.isna(raw_key) else str(raw_key).strip()
                raw_disp = mrow["Display Name"]
                disp_name = "" if pd.isna(raw_disp) else str(raw_disp).strip()
                raw_weight = mrow["Weight"]
                if pd.isna(raw_weight) or isinstance(raw_weight, bool):
                    raise ValueError(f"Weight for metric {m_key!r} must be a number.")
                weight_val = float(raw_weight)
                if not math.isfinite(weight_val) or weight_val < 0.0:
                    raise ValueError(
                        f"Weight for metric {m_key!r} must be a non-negative finite number."
                    )
                raw_order = mrow["Order"]
                if pd.isna(raw_order) or isinstance(raw_order, bool):
                    raise ValueError(f"Order for metric {m_key!r} must be an integer.")
                order_float = float(raw_order)
                if not math.isfinite(order_float) or not order_float.is_integer():
                    raise ValueError(
                        f"Order for metric {m_key!r} must be a finite integer."
                    )
                order_val = int(order_float)
                raw_dir = mrow["Direction"]
                dir_val = "" if pd.isna(raw_dir) else str(raw_dir).strip()
                raw_norm = mrow["Normalization"]
                norm_val = "" if pd.isna(raw_norm) else str(raw_norm).strip()
                active_val = bool(mrow["Active"])
                if m_key == BUILTIN_METRIC_ATTENDANCE_RELIABILITY:
                    if active_val or weight_val > 0.0:
                        att_gate_normalized = True
                    active_val = False
                    weight_val = 0.0
                updated_specs.append(
                    RankingMetricSpec(
                        metric_key=m_key,
                        display_name=disp_name,
                        weight=weight_val,
                        direction=dir_val,
                        normalization_mode=norm_val,
                        is_builtin=(m_key in BUILTIN_METRIC_KEYS)
                        or bool(mrow["Built-In"]),
                        is_active=active_val,
                        display_order=order_val,
                    )
                )
            _save_ranking_metrics_action(
                updated_specs, auth_context=ctx, session_factory=session_factory
            )
            if att_gate_normalized:
                st.session_state[_METRICS_FLASH_INFO_KEY] = (
                    "`attendance_reliability_pct` governs Stage 1 Tier Priority and "
                    "tie-breaking only, so it was saved as Inactive (weight 0)."
                )
            else:
                st.session_state.pop(_METRICS_FLASH_INFO_KEY, None)
            st.success("Saved ranking metric weights and definitions.")
            st.rerun()
        except (
            AuthorizationError,
            OverflowError,
            TypeError,
            ValueError,
            RuntimeError,
        ) as exc:
            st.error(f"Could not save metric definitions: {exc}")
        except (SQLAlchemyError, DatabaseConfigurationError, OSError, TimeoutError):
            logger.exception("Failed to save ranking metric definitions.")
            st.error("Unable to save metric definitions right now.")

    custom_metrics = [m for m in metrics if not m.is_builtin]
    with st.expander("➕ Add / Delete Custom Metric", expanded=False):
        mc1, mc2, mc3, mc4, mc5 = st.columns([1.1, 1.3, 0.8, 1.0, 1.0])
        with mc1:
            new_m_key = st.text_input(
                "Metric Key (snake_case):",
                placeholder="e.g., safety_score",
                key="ranking_add_metric_key",
            )
        with mc2:
            new_m_name = st.text_input(
                "Display Name:",
                placeholder="e.g., Safety Score",
                key="ranking_add_metric_name",
            )
        with mc3:
            new_m_weight = float(
                st.number_input(
                    "Weight:",
                    min_value=0.0,
                    value=10.0,
                    step=5.0,
                    key="ranking_add_metric_weight",
                )
            )
        with mc4:
            new_m_dir = str(
                st.selectbox(
                    "Direction:",
                    options=_DIRECTION_OPTIONS,
                    key="ranking_add_metric_direction",
                )
            )
        with mc5:
            new_m_norm = str(
                st.selectbox(
                    "Normalization:",
                    options=_NORM_MODE_OPTIONS,
                    key="ranking_add_metric_norm",
                )
            )
        if st.button(
            "➕ Add Custom Metric",
            key="ranking_btn_add_metric",
            disabled=db_degraded,
        ):
            clean_key = str(new_m_key or "").strip()
            if not clean_key or not _CUSTOM_METRIC_KEY_RE.match(clean_key):
                st.error(
                    "Metric key must be non-empty and contain only letters, digits, or underscores."
                )
            elif clean_key in BUILTIN_METRIC_KEYS:
                st.error(f"Metric key {clean_key!r} is reserved for a built-in metric.")
            else:
                try:
                    new_spec = RankingMetricSpec(
                        metric_key=clean_key,
                        display_name=(new_m_name or clean_key).strip(),
                        weight=new_m_weight,
                        direction=new_m_dir,
                        normalization_mode=new_m_norm,
                        is_builtin=False,
                        is_active=True,
                        display_order=len(metrics) + 1,
                    )
                    _save_ranking_metrics_action(
                        [new_spec], auth_context=ctx, session_factory=session_factory
                    )
                    st.success(f"Added custom metric `{clean_key}`.")
                    st.rerun()
                except (AuthorizationError, ValueError, RuntimeError) as exc:
                    st.error(f"Could not add custom metric: {exc}")
                except (
                    SQLAlchemyError,
                    DatabaseConfigurationError,
                    OSError,
                    TimeoutError,
                ):
                    logger.exception("Failed to add custom metric %s.", clean_key)
                    st.error("Unable to add custom metric right now.")

        if custom_metrics:
            d_col1, d_col2 = st.columns([2.0, 1.0])
            with d_col1:
                del_key = str(
                    st.selectbox(
                        "Select Custom Metric to Delete:",
                        options=[m.metric_key for m in custom_metrics],
                        key="ranking_delete_metric_select",
                    )
                )
            with d_col2:
                if st.button(
                    "🗑️ Delete Custom Metric",
                    key="ranking_btn_delete_metric",
                    width="stretch",
                    disabled=db_degraded,
                ):
                    try:
                        deleted = _delete_ranking_metric_action(
                            del_key, auth_context=ctx, session_factory=session_factory
                        )
                        if deleted:
                            st.success(f"Deleted custom metric `{del_key}`.")
                        else:
                            st.info(f"Custom metric `{del_key}` was already removed.")
                        st.rerun()
                    except (AuthorizationError, ValueError, RuntimeError) as exc:
                        st.error(f"Could not delete custom metric: {exc}")
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                    ):
                        logger.exception("Failed to delete custom metric %s.", del_key)
                        st.error("Unable to delete custom metric right now.")

    st.divider()

    # ------------------------------------------------------------------
    # 4. Driver Custom-Stat & Hard Floor Matrix + Safe CSV I/O
    # ------------------------------------------------------------------
    st.markdown("### 3. Driver Custom Stats, Hard Floors & CSV Import/Export")
    st.caption(
        "`Hard Floor` (`hard_min_wkly`) is strictly clamped to `0 <= Hard Floor <= Min Wkly`. "
        "Blank custom-metric cells are imputed using the fleet median."
    )
    matrix_df = _build_driver_matrix_df(drivers, custom_metrics, custom_values)
    matrix_col_cfg: dict[str, Any] = {
        "Hard Floor": st.column_config.NumberColumn(
            "Hard Floor", min_value=0, max_value=7, step=1, required=True
        )
    }
    edited_matrix_df = st.data_editor(
        matrix_df,
        width="stretch",
        hide_index=True,
        disabled=["Driver Name", "Shift", "Avail Days", "Min Wkly", "Max Wkly"],
        column_config=matrix_col_cfg,
        key="ranking_driver_matrix_editor",
    )
    if st.button(
        "💾 Save Driver Stats & Hard Floors",
        type="primary",
        key="ranking_btn_save_matrix",
        disabled=db_degraded,
    ):
        try:
            _save_driver_matrix_action(
                edited_matrix_df,
                drivers,
                custom_metrics,
                custom_values,
                auth_context=ctx,
                session_factory=session_factory,
            )
            st.success("Saved custom ranking values and clamped Hard Floors.")
            st.rerun()
        except (AuthorizationError, TypeError, ValueError, RuntimeError) as exc:
            st.error(f"Could not save driver stats matrix: {exc}")
        except (SQLAlchemyError, DatabaseConfigurationError, OSError, TimeoutError):
            logger.exception("Failed to save driver stats & hard floors.")
            st.error("Unable to save driver stats matrix right now.")

    csv_col1, csv_col2 = st.columns([1.0, 1.4])
    with csv_col1:
        csv_template = export_ranking_stats_csv(drivers, custom_metrics, custom_values)
        st.download_button(
            label="⬇️ Download Custom Stats CSV Template",
            data=csv_template.encode("utf-8"),
            file_name="driver_ranking_stats.csv",
            mime="text/csv",
            key="ranking_csv_download_btn",
            width="stretch",
        )
        if not custom_metrics:
            st.caption(
                "Add a custom metric above before uploading custom stat values via CSV."
            )
    with csv_col2:
        uploaded_csv = st.file_uploader(
            "Upload Custom Stats CSV:",
            type=["csv"],
            key="ranking_csv_uploader",
        )
        if uploaded_csv is not None and st.button(
            "📥 Import Custom Stats CSV",
            key="ranking_btn_import_csv",
            disabled=db_degraded,
        ):
            try:
                parsed_res = _import_ranking_csv_action(
                    uploaded_csv.getvalue(),
                    custom_metrics=custom_metrics,
                    auth_context=ctx,
                    session_factory=session_factory,
                )
                st.success(
                    f"Imported {len(parsed_res.values)} stat value(s) across "
                    f"{parsed_res.row_count} driver row(s)."
                )
                st.rerun()
            except (AuthorizationError, ValueError, RuntimeError) as exc:
                st.error(f"CSV import failed: {exc}")
            except (SQLAlchemyError, DatabaseConfigurationError, OSError, TimeoutError):
                logger.exception("Failed to import ranking stats CSV.")
                st.error("Unable to import CSV values right now.")

    st.divider()

    # ------------------------------------------------------------------
    # 5. Live Morning & Afternoon Leaderboards + Breakdown
    # ------------------------------------------------------------------
    st.markdown("### 4. Live Per-Shift Leaderboards & Performance Breakdown")
    st.caption(
        "Automated order per shift: **1) Attendance Tier** (Tier 1 before Tier 2) → "
        "**2) Performance Score** (descending) → **3) Attendance Reliability %** (descending) → "
        "**4) Driver Name**. Manual pins override final rank only."
    )
    lb_am, lb_pm = st.tabs(["🌅 Morning Shift", "🌆 Afternoon Shift"])
    with lb_am:
        am_df = _build_shift_leaderboard_df(snapshots, "Morning")
        if am_df.empty:
            st.info("No Morning shift drivers found.")
        else:
            st.dataframe(am_df, width="stretch", hide_index=True)
    with lb_pm:
        pm_df = _build_shift_leaderboard_df(snapshots, "Afternoon")
        if pm_df.empty:
            st.info("No Afternoon shift drivers found.")
        else:
            st.dataframe(pm_df, width="stretch", hide_index=True)

    with st.expander("📊 Weighted Performance Contribution Breakdown", expanded=False):
        st.caption(
            "Shows each metric's raw input, normalization mode, 0–100 normalized score, "
            "effective weight share, and weighted points contributing to Performance Score."
        )
        bd_am, bd_pm = st.tabs(["🌅 Morning Breakdown", "🌆 Afternoon Breakdown"])
        with bd_am:
            am_bd_df = _build_performance_breakdown_df(snapshots, "Morning")
            if am_bd_df.empty:
                st.info("No Morning metric breakdown rows available.")
            else:
                st.dataframe(am_bd_df, width="stretch", hide_index=True)
        with bd_pm:
            pm_bd_df = _build_performance_breakdown_df(snapshots, "Afternoon")
            if pm_bd_df.empty:
                st.info("No Afternoon metric breakdown rows available.")
            else:
                st.dataframe(pm_bd_df, width="stretch", hide_index=True)

    st.divider()

    # ------------------------------------------------------------------
    # 6. Inline Manual Rank Override Editor (`D-013c`)
    # ------------------------------------------------------------------
    st.markdown("### 5. Manual Rank Overrides (`D-013c`)")
    st.caption(
        "Manual rank overrides pin **`final_shift_rank` only** (including overriding automated "
        "Tier 1 → Tier 2 ordering when explicitly needed) — they do not alter a driver's "
        "attendance **Tier** or Tier 2 **Effective Min–Max** bounds."
    )
    driver_names = sorted(d.name for d in drivers)
    if driver_names:
        o_c1, o_c2, o_c3, o_c4 = st.columns([1.2, 0.7, 1.8, 1.1])
        with o_c1:
            ov_driver = str(
                st.selectbox(
                    "Driver:",
                    options=driver_names,
                    key="ranking_override_driver",
                )
            )
        with o_c2:
            ov_rank = int(
                st.number_input(
                    "Pinned Rank (#):",
                    min_value=1,
                    max_value=max(1, len(drivers)),
                    value=1,
                    step=1,
                    key="ranking_override_rank",
                )
            )
        with o_c3:
            ov_reason = str(
                st.text_input(
                    "Override Reason (Required):",
                    placeholder="e.g., Senior trainer route continuity",
                    key="ranking_override_reason",
                )
                or ""
            )
        with o_c4:
            if st.button(
                "📌 Save Rank Override",
                type="primary",
                key="ranking_btn_save_override",
                width="stretch",
                disabled=db_degraded,
            ):
                try:
                    _save_rank_override_action(
                        ov_driver,
                        ov_rank,
                        ov_reason,
                        auth_context=ctx,
                        session_factory=session_factory,
                    )
                    st.success(f"Pinned {ov_driver} to rank #{ov_rank}.")
                    st.rerun()
                except (AuthorizationError, ValueError, RuntimeError) as exc:
                    st.error(f"Could not save rank override: {exc}")
                except (
                    SQLAlchemyError,
                    DatabaseConfigurationError,
                    OSError,
                    TimeoutError,
                ):
                    logger.exception("Failed to save manual rank override.")
                    st.error("Unable to save rank override right now.")

            if st.button(
                "🗑️ Clear Override",
                key="ranking_btn_clear_override",
                width="stretch",
                disabled=db_degraded,
            ):
                try:
                    removed = _clear_rank_override_action(
                        ov_driver, auth_context=ctx, session_factory=session_factory
                    )
                    if removed:
                        st.success(f"Cleared manual rank override for {ov_driver}.")
                    else:
                        st.info(f"No manual rank override set for {ov_driver}.")
                    st.rerun()
                except (AuthorizationError, ValueError, RuntimeError) as exc:
                    st.error(f"Could not clear rank override: {exc}")
                except (
                    SQLAlchemyError,
                    DatabaseConfigurationError,
                    OSError,
                    TimeoutError,
                ):
                    logger.exception("Failed to clear manual rank override.")
                    st.error("Unable to clear rank override right now.")

    if overrides:
        ov_df = pd.DataFrame(
            [
                {
                    "Driver": ov.driver_name,
                    "Pinned Rank": int(ov.manual_rank),
                    "Reason": ov.override_reason,
                    "Updated By": ov.updated_by,
                }
                for ov in overrides
            ]
        )
        st.dataframe(ov_df, width="stretch", hide_index=True)

    st.divider()

    # ------------------------------------------------------------------
    # 7. Shadow Comparison & Reviewed Ranking Mode Switch (`35b`, `D-014c`)
    # ------------------------------------------------------------------
    st.markdown("### 6. Shadow Comparison & Ranking Mode Switch")
    if policy.use_scorecard_ranking_inputs:
        st.info(
            "Active Ranking Mode: **Performance Scorecard** "
            "(`use_scorecard_ranking_inputs=True`). Within-tier ranks use verified "
            "Samsara scorecard inputs; you may return to Legacy mode at any time."
        )
    else:
        st.info(
            "Active Ranking Mode: **Legacy Metrics** "
            "(`use_scorecard_ranking_inputs=False`). Review the read-only shadow "
            "comparison below and confirm consent before activating Performance Scorecard mode."
        )

    stale_flash = st.session_state.pop(_SCORECARD_STALE_NOTICE_KEY, None)
    if isinstance(stale_flash, str) and stale_flash.strip():
        st.warning(stale_flash)

    comparison: ScorecardModeComparisonResult | None = None
    comparison_load_failed = False
    if db_degraded:
        st.warning(
            "Shadow comparison and ranking mode switching are disabled while the "
            "database is in degraded mode."
        )
    else:
        try:
            comparison = _load_scorecard_comparison_action(
                drivers,
                auth_context=ctx,
                session_factory=session_factory,
                db_degraded=False,
            )
        except AuthorizationError:
            st.error(
                "Dispatch Manager authorization is required to compare ranking modes."
            )
            comparison_load_failed = True
        except (
            SQLAlchemyError,
            DatabaseConfigurationError,
            OSError,
            TimeoutError,
            RuntimeError,
            ValueError,
        ):
            logger.exception("Failed to load shadow scorecard mode comparison.")
            st.error("Unable to load shadow scorecard comparison right now.")
            comparison_load_failed = True

    if comparison is not None:
        st.caption(
            f"Read-only shadow cut ({comparison.window.start_date.isoformat()} to "
            f"{comparison.window.end_date.isoformat()}) | "
            f"Moved drivers: **{comparison.moved_driver_count}** | "
            f"Insufficient scorecard data: **{comparison.insufficient_data_driver_count}** | "
            f"Reviewer: `{comparison.reviewer_actor}` | "
            f"Fingerprint: `{comparison.comparison_fingerprint[:16]}…`"
        )
        comp_df = _build_scorecard_comparison_df(comparison)
        if comp_df.empty:
            st.info("No active drivers available for shadow comparison.")
        else:
            st.dataframe(comp_df, width="stretch", hide_index=True)

        consent_invalidated = _sync_scorecard_activation_consent_state(
            comparison.comparison_fingerprint
        )
        if consent_invalidated and not policy.use_scorecard_ranking_inputs:
            st.warning(
                "The shadow comparison changed since your last review (new import, "
                "policy/data edit, or manager change). Please review the updated "
                "comparison and re-confirm consent before activating."
            )

    if not policy.use_scorecard_ranking_inputs:
        controls_locked = db_degraded or comparison is None or comparison_load_failed
        activate_consent = bool(
            st.checkbox(
                "I have reviewed the Legacy vs. Performance Scorecard comparison above "
                "and approve switching to Performance Scorecard ranking mode.",
                value=False,
                key=_SCORECARD_ACTIVATE_ACK_KEY,
                disabled=controls_locked,
            )
        )
        if st.button(
            "✅ Activate Scorecard Ranking Mode",
            type="primary",
            key="ranking_btn_activate_perf_mode",
            disabled=controls_locked or not activate_consent,
        ):
            assert comparison is not None
            try:
                _activate_scorecard_mode_action(
                    drivers,
                    reviewed_fingerprint=comparison.comparison_fingerprint,
                    auth_context=ctx,
                    session_factory=session_factory,
                )
                st.session_state[_SCORECARD_ACTIVATE_ACK_RESET_PENDING_KEY] = True
                st.success("Activated Performance Scorecard ranking mode.")
                st.rerun()
            except StaleActivationComparisonError as exc:
                st.session_state[_SCORECARD_ACTIVATE_ACK_RESET_PENDING_KEY] = True
                st.session_state[_SCORECARD_ACTIVATE_FP_KEY] = (
                    exc.fresh_comparison.comparison_fingerprint
                )
                stale_msg = (
                    "Reviewed comparison is stale (underlying data or manager changed). "
                    "Consent has been reset; review the refreshed comparison below before activating."
                )
                st.session_state[_SCORECARD_STALE_NOTICE_KEY] = stale_msg
                st.warning(stale_msg)
                fresh_df = _build_scorecard_comparison_df(exc.fresh_comparison)
                if not fresh_df.empty:
                    st.dataframe(fresh_df, width="stretch", hide_index=True)
                st.rerun()
            except (
                AuthorizationError,
                TypeError,
                ValueError,
                _DegradedDatabaseError,
            ) as exc:
                st.error(f"Could not activate scorecard ranking mode: {exc}")
            except (
                SQLAlchemyError,
                DatabaseConfigurationError,
                OSError,
                TimeoutError,
                RuntimeError,
            ):
                logger.exception("Failed to activate scorecard ranking mode.")
                st.error("Unable to activate scorecard ranking mode right now.")
    else:
        if st.button(
            "↩️ Return to Legacy Ranking Mode",
            key="ranking_btn_return_legacy_mode",
            disabled=db_degraded,
        ):
            try:
                _deactivate_scorecard_mode_action(
                    drivers,
                    auth_context=ctx,
                    session_factory=session_factory,
                )
                st.session_state[_SCORECARD_ACTIVATE_ACK_RESET_PENDING_KEY] = True
                st.success(
                    "Returned to Legacy ranking mode. Scorecard settings and "
                    "performance history were preserved."
                )
                st.rerun()
            except (
                AuthorizationError,
                TypeError,
                ValueError,
                _DegradedDatabaseError,
            ) as exc:
                st.error(f"Could not return to legacy ranking mode: {exc}")
            except (
                SQLAlchemyError,
                DatabaseConfigurationError,
                OSError,
                TimeoutError,
                RuntimeError,
            ):
                logger.exception("Failed to deactivate scorecard ranking mode.")
                st.error("Unable to return to legacy ranking mode right now.")

    st.divider()

    # ------------------------------------------------------------------
    # 8. Immutable Ranking Snapshot History (`35b`, `D-014i`, Read-Only)
    # ------------------------------------------------------------------
    st.markdown("### 7. Immutable Ranking Snapshot History")
    st.caption(
        "Append-only chronological audit history of policy changes, Samsara imports, "
        "and ranking mode switches (strictly read-only — snapshots cannot be edited or deleted)."
    )
    if db_degraded:
        st.info(
            "Ranking snapshot history is unavailable while the database is in degraded mode."
        )
    else:
        try:
            history_snaps = _load_ranking_snapshots_action(
                limit=_SNAPSHOT_HISTORY_DEFAULT_LIMIT,
                auth_context=ctx,
                session_factory=session_factory,
                db_degraded=False,
            )
        except AuthorizationError:
            st.error(
                "Dispatch Manager authorization is required to view ranking snapshot history."
            )
        except (
            SQLAlchemyError,
            DatabaseConfigurationError,
            OSError,
            TimeoutError,
            RuntimeError,
            ValueError,
        ):
            logger.exception("Failed to load immutable ranking snapshot history.")
            st.error("Unable to load ranking snapshot history right now.")
        else:
            if not history_snaps:
                st.info("No ranking snapshots recorded yet.")
            else:
                st.dataframe(
                    _build_ranking_snapshot_history_df(history_snaps),
                    width="stretch",
                    hide_index=True,
                )
