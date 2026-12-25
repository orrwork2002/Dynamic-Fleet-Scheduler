"""Manager-only Coaching Notes & Frozen Performance Reviews section (`src/ui/scorecard_coaching.py`, Row 31a).

Enforces fail-closed server-side `require_explicit_manager(auth_context)` before
any DB query or UI render, delegates all persistence and atomic snapshot writes
to `src.performance_service`, isolates transient form state under `coaching_*`
keys so switching drivers can never leak private `manager_notes` or submit onto
a stale driver, and renders historical frozen reviews strictly from their
persisted immutable `kpi_payload`.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import pandas as pd
import streamlit as st
import streamlit.components.v1 as st_components

from src.auth import AuthContext, AuthorizationError, require_explicit_manager
from src.history_store import run_async
from src.models import get_hub_today
from src.performance_engine import (
    PT_TZ,
    format_seconds_hm,
    round_half_up_pct,
)
from src.performance_models import (
    CoachingStatus,
    DateWindow,
    DriverCoachingRecordDTO,
    DriverScorecardProjection,
    PerformanceReviewSnapshotDTO,
)
from src.performance_service import (
    PerformanceConflictError,
    PerformanceNotFoundError,
    SessionFactory,
    create_coaching_record,
    export_employee_print_document,
    save_performance_review_snapshot,
    update_coaching_record,
)
from src.scorecard_export import EmployeePrintDocument

logger = logging.getLogger(__name__)

_COACHING_ACTIVE_DRIVER_KEY = "coaching_active_driver_key"
_COACHING_PRINT_ACTIVE_DRIVER_KEY = "coaching_print_active_driver_key"
_COACHING_PRINT_ACTIVE_WINDOW_START_KEY = "coaching_print_active_window_start"
_COACHING_PRINT_ACTIVE_WINDOW_END_KEY = "coaching_print_active_window_end"
_COACHING_PRINT_PREVIEW_OPEN_KEY = "coaching_print_preview_open"
_COACHING_PRINT_TRACKING_KEYS: frozenset[str] = frozenset(
    {
        _COACHING_PRINT_ACTIVE_DRIVER_KEY,
        _COACHING_PRINT_ACTIVE_WINDOW_START_KEY,
        _COACHING_PRINT_ACTIVE_WINDOW_END_KEY,
    }
)
_KEEP: Any = object()

_COACHING_FORM_INPUT_KEYS: tuple[str, ...] = (
    "coaching_date",
    "coaching_status",
    "coaching_has_follow_up",
    "coaching_follow_up_date",
    "coaching_agreed_objectives",
    "coaching_manager_notes",
    "coaching_attach_review_snapshot",
)

_COACHING_EDIT_KEYS: tuple[str, ...] = (
    "coaching_edit_record_id",
    "coaching_edit_expected_version",
    "coaching_edit_driver_key",
    "coaching_edit_date",
    "coaching_edit_status",
    "coaching_edit_has_follow_up",
    "coaching_edit_follow_up_date",
    "coaching_edit_agreed_objectives",
    "coaching_edit_manager_notes",
)

COACHING_PENDING_FORM_RESET_KEY: str = "coaching_pending_form_reset"
COACHING_PENDING_EDIT_RESET_KEY: str = "coaching_pending_edit_reset"
COACHING_FEEDBACK_SUCCESS_KEY: str = "coaching_feedback_success"

_COACHING_FEEDBACK_KEYS: tuple[str, ...] = (
    "coaching_feedback_error",
    COACHING_FEEDBACK_SUCCESS_KEY,
)


@dataclass(frozen=True)
class FrozenReviewSummaryDTO:
    """Immutable historical review summary extracted strictly from `snapshot.kpi_payload`."""

    snapshot_id: int | None
    driver_key: str
    driver_label: str
    as_of_pt_text: str
    window_label: str
    actor: str
    coaching_record_id: int | None
    driving_target_minutes: int | None
    driving_target_hm: str
    total_shifts: int
    raw_avg_driving_hm: str
    adjusted_avg_driving_hm: str
    credited_drive_score_text: str
    adjusted_target_attainment_text: str
    on_time_pct_text: str
    reliability_pct_text: str
    pooled_speeding_text: str
    source_batch_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class ScorecardCoachingResult:
    """Result returned by `render_scorecard_coaching_section`."""

    driver_key: str
    state_was_reset: bool = False
    created_coaching: DriverCoachingRecordDTO | None = None
    updated_coaching: DriverCoachingRecordDTO | None = None
    saved_review_snapshot: PerformanceReviewSnapshotDTO | None = None
    compared_review_summary: FrozenReviewSummaryDTO | None = None
    frozen_review_summaries: tuple[FrozenReviewSummaryDTO, ...] = ()
    error_message: str | None = None


@dataclass(frozen=True)
class ScorecardPrintResult:
    """Result returned by `render_employee_print_section` (Row 31b)."""

    driver_key: str
    window: DateWindow
    document: EmployeePrintDocument | None = None
    preview_open: bool = False
    preview_state_was_reset: bool = False
    error_message: str | None = None


def _format_optional_hm(seconds: Any) -> str:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return "Unavailable"
    return format_seconds_hm(float(seconds))


def _format_optional_pct(value: Any, *, decimals: int = 1) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "Unavailable"
    return f"{round_half_up_pct(float(value), decimals=decimals)}%"


def _coerce_optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return int(value)


def clear_coaching_form_inputs(session_state: MutableMapping[Any, Any]) -> None:
    """Clears transient create-coaching form keys under `coaching_`."""
    for key in _COACHING_FORM_INPUT_KEYS:
        session_state.pop(key, None)


def clear_coaching_edit_state(session_state: MutableMapping[Any, Any]) -> None:
    """Clears active coaching edit-mode keys under `coaching_`."""
    for key in _COACHING_EDIT_KEYS:
        session_state.pop(key, None)


def reset_transient_coaching_state(
    session_state: MutableMapping[Any, Any],
    *,
    driver_key: str,
) -> bool:
    """Clears ALL transient `coaching_*` keys immediately when the selected driver changes."""
    prev_driver = session_state.get(_COACHING_ACTIVE_DRIVER_KEY)
    changed = prev_driver is not None and prev_driver != driver_key
    if changed:
        stale_keys = [
            key
            for key in list(session_state.keys())
            if str(key).startswith("coaching_")
            and str(key) != _COACHING_ACTIVE_DRIVER_KEY
            and str(key) not in _COACHING_PRINT_TRACKING_KEYS
        ]
        for key in stale_keys:
            session_state.pop(key, None)
    session_state[_COACHING_ACTIVE_DRIVER_KEY] = driver_key
    return changed


def reset_print_preview_state(
    session_state: MutableMapping[Any, Any],
    *,
    driver_key: str,
    window: DateWindow,
) -> bool:
    """Clears active print preview state whenever selected driver OR reporting window changes."""
    prev_driver = session_state.get(_COACHING_PRINT_ACTIVE_DRIVER_KEY)
    prev_start = session_state.get(_COACHING_PRINT_ACTIVE_WINDOW_START_KEY)
    prev_end = session_state.get(_COACHING_PRINT_ACTIVE_WINDOW_END_KEY)
    next_start = window.start_date.isoformat()
    next_end = window.end_date.isoformat()

    changed = prev_driver is not None and (
        prev_driver != driver_key or prev_start != next_start or prev_end != next_end
    )
    if changed:
        session_state.pop(_COACHING_PRINT_PREVIEW_OPEN_KEY, None)

    session_state[_COACHING_PRINT_ACTIVE_DRIVER_KEY] = driver_key
    session_state[_COACHING_PRINT_ACTIVE_WINDOW_START_KEY] = next_start
    session_state[_COACHING_PRINT_ACTIVE_WINDOW_END_KEY] = next_end
    return changed


def build_frozen_review_summary(
    snapshot: PerformanceReviewSnapshotDTO,
) -> FrozenReviewSummaryDTO:
    """Extracts display KPIs strictly from persisted immutable `snapshot.kpi_payload`."""
    kpi: Mapping[str, Any] = snapshot.kpi_payload
    policy_map = kpi.get("policy")
    prod_map = kpi.get("productivity")
    att_map = kpi.get("attendance")
    safety_map = kpi.get("safety")

    policy = policy_map if isinstance(policy_map, Mapping) else {}
    prod = prod_map if isinstance(prod_map, Mapping) else {}
    att = att_map if isinstance(att_map, Mapping) else {}
    safety = safety_map if isinstance(safety_map, Mapping) else {}

    target_min = _coerce_optional_int(policy.get("driving_target_minutes"))
    if target_min is None:
        target_min = _coerce_optional_int(prod.get("driving_target_minutes"))
    target_hm = (
        format_seconds_hm(target_min * 60) if target_min is not None else "Unavailable"
    )

    total_shifts = _coerce_optional_int(prod.get("total_shifts")) or 0
    bridge_prec = _coerce_optional_int(safety.get("bridge_precision"))
    speed_decimals = bridge_prec if bridge_prec is not None else 2

    as_of_pt = snapshot.as_of_utc.astimezone(PT_TZ).strftime("%Y-%m-%d %I:%M %p PT")
    window_label = (
        f"{snapshot.window.start_date.isoformat()} to "
        f"{snapshot.window.end_date.isoformat()}"
    )

    return FrozenReviewSummaryDTO(
        snapshot_id=snapshot.snapshot_id,
        driver_key=snapshot.driver_identity.canonical_key,
        driver_label=snapshot.driver_identity.display_label,
        as_of_pt_text=as_of_pt,
        window_label=window_label,
        actor=snapshot.actor,
        coaching_record_id=snapshot.coaching_record_id,
        driving_target_minutes=target_min,
        driving_target_hm=target_hm,
        total_shifts=total_shifts,
        raw_avg_driving_hm=_format_optional_hm(prod.get("raw_avg_driving_seconds")),
        adjusted_avg_driving_hm=_format_optional_hm(
            prod.get("adjusted_avg_driving_seconds")
        ),
        credited_drive_score_text=_format_optional_pct(
            prod.get("credited_drive_score_pct"), decimals=1
        ),
        adjusted_target_attainment_text=_format_optional_pct(
            prod.get("adjusted_target_attainment_pct"), decimals=1
        ),
        on_time_pct_text=_format_optional_pct(att.get("on_time_pct"), decimals=1),
        reliability_pct_text=_format_optional_pct(
            att.get("attendance_reliability_pct"), decimals=1
        ),
        pooled_speeding_text=_format_optional_pct(
            safety.get("pooled_speeding_pct"), decimals=speed_decimals
        ),
        source_batch_ids=tuple(snapshot.source_batch_ids),
    )


def build_frozen_review_comparison_df(
    snapshot: PerformanceReviewSnapshotDTO,
    current_projection: DriverScorecardProjection,
) -> pd.DataFrame:
    """Builds a side-by-side comparison DataFrame between an immutable frozen review and live scorecard."""
    frozen = build_frozen_review_summary(snapshot)
    prod = current_projection.productivity
    att = current_projection.attendance
    safety = current_projection.safety
    cur_window = (
        f"{current_projection.window.start_date.isoformat()} to "
        f"{current_projection.window.end_date.isoformat()}"
    )
    frozen_col = f"Frozen Review #{frozen.snapshot_id or '—'} ({frozen.window_label})"
    current_col = f"Current Scorecard ({cur_window})"

    cur_speed_decimals = (
        safety.bridge_precision if safety.bridge_precision is not None else 2
    )
    rows = [
        {
            "Metric": "Driving Target",
            frozen_col: f"{frozen.driving_target_hm} ({frozen.driving_target_minutes} min)"
            if frozen.driving_target_minutes is not None
            else "Unavailable",
            current_col: f"{format_seconds_hm(prod.driving_target_minutes * 60)} "
            f"({prod.driving_target_minutes} min)",
        },
        {
            "Metric": "Total Shifts",
            frozen_col: str(frozen.total_shifts),
            current_col: str(prod.total_shifts),
        },
        {
            "Metric": "Raw Mean Drive",
            frozen_col: frozen.raw_avg_driving_hm,
            current_col: _format_optional_hm(prod.raw_avg_driving_seconds),
        },
        {
            "Metric": "Adjusted Mean Drive",
            frozen_col: frozen.adjusted_avg_driving_hm,
            current_col: _format_optional_hm(prod.adjusted_avg_driving_seconds),
        },
        {
            "Metric": "Credited Drive Score",
            frozen_col: frozen.credited_drive_score_text,
            current_col: _format_optional_pct(
                prod.credited_drive_score_pct, decimals=1
            ),
        },
        {
            "Metric": "Target Attainment (Adjusted)",
            frozen_col: frozen.adjusted_target_attainment_text,
            current_col: _format_optional_pct(
                prod.adjusted_target_attainment_pct, decimals=1
            ),
        },
        {
            "Metric": "Verified On-Time %",
            frozen_col: frozen.on_time_pct_text,
            current_col: _format_optional_pct(att.on_time_pct, decimals=1),
        },
        {
            "Metric": "Reliability %",
            frozen_col: frozen.reliability_pct_text,
            current_col: _format_optional_pct(
                att.attendance_reliability_pct, decimals=1
            ),
        },
        {
            "Metric": "Pooled Speeding %",
            frozen_col: frozen.pooled_speeding_text,
            current_col: _format_optional_pct(
                safety.pooled_speeding_pct, decimals=cur_speed_decimals
            ),
        },
    ]
    return pd.DataFrame(rows)


def build_coaching_history_df(
    records: Sequence[DriverCoachingRecordDTO],
) -> pd.DataFrame:
    """Builds the formatted historical coaching records DataFrame (Manager-only)."""
    rows: list[dict[str, Any]] = []
    for rec in records:
        rows.append(
            {
                "ID": rec.coaching_id if rec.coaching_id is not None else "—",
                "Date": rec.coaching_date.isoformat(),
                "Status": rec.status.value,
                "Follow-Up": (
                    rec.follow_up_date.isoformat()
                    if rec.follow_up_date is not None
                    else "—"
                ),
                "Agreed Objectives": rec.agreed_objectives,
                "Manager Notes (Private)": rec.manager_notes or "—",
                "Attached Review": (
                    f"#{rec.attached_review_snapshot_id}"
                    if rec.attached_review_snapshot_id is not None
                    else "—"
                ),
                "Version": rec.version,
                "Updated By": rec.updated_by,
            }
        )
    return pd.DataFrame(rows)


def build_frozen_reviews_df(
    snapshots: Sequence[PerformanceReviewSnapshotDTO],
) -> pd.DataFrame:
    """Builds the formatted immutable frozen review history DataFrame."""
    rows: list[dict[str, Any]] = []
    for snap in snapshots:
        summary = build_frozen_review_summary(snap)
        rows.append(
            {
                "Snapshot ID": (
                    f"#{summary.snapshot_id}"
                    if summary.snapshot_id is not None
                    else "—"
                ),
                "Saved At (PT)": summary.as_of_pt_text,
                "Window": summary.window_label,
                "Target": summary.driving_target_hm,
                "Adj Mean Drive": summary.adjusted_avg_driving_hm,
                "Credited Score": summary.credited_drive_score_text,
                "Target Attainment": summary.adjusted_target_attainment_text,
                "On-Time %": summary.on_time_pct_text,
                "Speeding %": summary.pooled_speeding_text,
                "Linked Coaching": (
                    f"#{summary.coaching_record_id}"
                    if summary.coaching_record_id is not None
                    else "Standalone"
                ),
                "Saved By": summary.actor,
            }
        )
    return pd.DataFrame(rows)


def submit_create_coaching_record(
    *,
    driver_key: str,
    projection: DriverScorecardProjection,
    coaching_date: date,
    agreed_objectives: str,
    manager_notes: str = "",
    follow_up_date: date | None = None,
    status: CoachingStatus | str = CoachingStatus.OPEN,
    attach_review_snapshot: bool = False,
    as_of_date: date | None = None,
    db_degraded: bool = False,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> tuple[DriverCoachingRecordDTO, PerformanceReviewSnapshotDTO | None]:
    """Enforces manager auth, degraded-DB guard, and driver binding before creating coaching."""
    ctx = require_explicit_manager(auth_context)
    if db_degraded:
        raise RuntimeError(
            "Database connection is degraded; saving coaching records is disabled."
        )

    active_key = projection.driver_identity.canonical_key
    if driver_key.strip() != active_key:
        raise ValueError(
            "Coaching submission target is stale and does not match the currently selected driver."
        )

    clean_objectives = agreed_objectives.strip()
    if not clean_objectives:
        raise ValueError("Agreed objectives cannot be empty.")
    if follow_up_date is not None and follow_up_date < coaching_date:
        raise ValueError("Follow-up date cannot precede coaching date.")

    resolved_status = (
        status
        if isinstance(status, CoachingStatus)
        else CoachingStatus(str(status).strip())
    )
    runner = async_runner if async_runner is not None else run_async
    return runner(
        create_coaching_record(
            driver_identity=projection.driver_identity,
            coaching_date=coaching_date,
            agreed_objectives=clean_objectives,
            manager_notes=manager_notes.strip(),
            follow_up_date=follow_up_date,
            status=resolved_status,
            attach_review_window=projection.window if attach_review_snapshot else None,
            as_of_date=as_of_date,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )


def submit_update_coaching_record(
    *,
    coaching_id: int,
    expected_version: int,
    driver_key: str,
    projection: DriverScorecardProjection,
    coaching_date: date | None = None,
    agreed_objectives: str | None = None,
    manager_notes: Any = _KEEP,
    follow_up_date: Any = _KEEP,
    status: CoachingStatus | str | None = None,
    db_degraded: bool = False,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> DriverCoachingRecordDTO:
    """Enforces manager auth, degraded-DB guard, driver ownership, and optimistic version lock."""
    ctx = require_explicit_manager(auth_context)
    if db_degraded:
        raise RuntimeError(
            "Database connection is degraded; updating coaching records is disabled."
        )

    active_key = projection.driver_identity.canonical_key
    if driver_key.strip() != active_key:
        raise ValueError(
            "Coaching edit target is stale and does not match the currently selected driver."
        )

    owned = any(rec.coaching_id == coaching_id for rec in projection.coaching_records)
    if not owned:
        raise ValueError(
            "Selected coaching record is stale or does not belong to the active driver."
        )

    clean_objectives: str | None = None
    if agreed_objectives is not None:
        clean_objectives = agreed_objectives.strip()
        if not clean_objectives:
            raise ValueError("Agreed objectives cannot be empty.")

    if (
        coaching_date is not None
        and follow_up_date is not _KEEP
        and follow_up_date is not None
        and follow_up_date < coaching_date
    ):
        raise ValueError("Follow-up date cannot precede coaching date.")

    resolved_status: CoachingStatus | None = None
    if status is not None:
        resolved_status = (
            status
            if isinstance(status, CoachingStatus)
            else CoachingStatus(str(status).strip())
        )

    update_kwargs: dict[str, Any] = {
        "expected_version": expected_version,
        "coaching_date": coaching_date,
        "agreed_objectives": clean_objectives,
        "status": resolved_status,
        "auth_context": ctx,
        "session_factory": session_factory,
    }
    if manager_notes is not _KEEP:
        update_kwargs["manager_notes"] = (
            manager_notes.strip() if isinstance(manager_notes, str) else manager_notes
        )
    if follow_up_date is not _KEEP:
        update_kwargs["follow_up_date"] = follow_up_date

    runner = async_runner if async_runner is not None else run_async
    return runner(update_coaching_record(coaching_id, **update_kwargs))


def submit_save_frozen_review(
    *,
    driver_key: str,
    projection: DriverScorecardProjection,
    as_of_date: date | None = None,
    db_degraded: bool = False,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> PerformanceReviewSnapshotDTO:
    """Enforces manager auth, degraded-DB guard, and driver binding before freezing a review."""
    ctx = require_explicit_manager(auth_context)
    if db_degraded:
        raise RuntimeError(
            "Database connection is degraded; saving frozen reviews is disabled."
        )

    active_key = projection.driver_identity.canonical_key
    if driver_key.strip() != active_key:
        raise ValueError(
            "Frozen review target is stale and does not match the currently selected driver."
        )

    runner = async_runner if async_runner is not None else run_async
    return runner(
        save_performance_review_snapshot(
            projection.driver_identity,
            window=projection.window,
            as_of_date=as_of_date,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )


def _populate_edit_state(
    session_state: MutableMapping[Any, Any],
    *,
    record: DriverCoachingRecordDTO,
    driver_key: str,
) -> None:
    session_state["coaching_edit_record_id"] = record.coaching_id
    session_state["coaching_edit_expected_version"] = record.version
    session_state["coaching_edit_driver_key"] = driver_key
    session_state["coaching_edit_date"] = record.coaching_date
    session_state["coaching_edit_status"] = record.status.value
    session_state["coaching_edit_has_follow_up"] = record.follow_up_date is not None
    session_state["coaching_edit_follow_up_date"] = (
        record.follow_up_date
        if record.follow_up_date is not None
        else record.coaching_date + timedelta(days=14)
    )
    session_state["coaching_edit_agreed_objectives"] = record.agreed_objectives
    session_state["coaching_edit_manager_notes"] = record.manager_notes


def render_scorecard_coaching_section(
    *,
    projection: DriverScorecardProjection,
    db_degraded: bool = False,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    as_of_date: date | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> ScorecardCoachingResult | None:
    """Renders Section 5: Manager-only coaching notes, standalone freeze, and frozen review history."""
    try:
        ctx = require_explicit_manager(auth_context)
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to manage coaching notes and frozen reviews."
        )
        return None

    is_degraded = bool(db_degraded or st.session_state.get("db_read_error", False))
    driver_key = projection.driver_identity.canonical_key
    state_was_reset = reset_transient_coaching_state(
        st.session_state,
        driver_key=driver_key,
    )
    if bool(st.session_state.pop(COACHING_PENDING_FORM_RESET_KEY, False)):
        clear_coaching_form_inputs(st.session_state)
    if bool(st.session_state.pop(COACHING_PENDING_EDIT_RESET_KEY, False)):
        clear_coaching_edit_state(st.session_state)
    ref_today = as_of_date if as_of_date is not None else get_hub_today()

    st.subheader("5. Coaching Notes & Frozen Performance Reviews")
    if is_degraded:
        st.warning(
            "Database connection is degraded. Saving coaching notes and frozen reviews is disabled."
        )
    flash_success = st.session_state.pop(COACHING_FEEDBACK_SUCCESS_KEY, None)
    if isinstance(flash_success, str) and flash_success:
        st.success(flash_success)

    created_coaching: DriverCoachingRecordDTO | None = None
    updated_coaching: DriverCoachingRecordDTO | None = None
    saved_review_snapshot: PerformanceReviewSnapshotDTO | None = None
    error_message: str | None = None

    # --- A. One-click standalone frozen review ---
    st.markdown("**Freeze Current Scorecard Snapshot**")
    st.caption(
        f"Captures an immutable point-in-time review for {projection.driver_identity.display_label} "
        f"({projection.window.start_date.isoformat()} to {projection.window.end_date.isoformat()}). "
        "Saved reviews are never re-evaluated if policy targets change later."
    )
    if st.button(
        "Save Frozen Review",
        key="coaching_save_frozen_review_btn",
        disabled=is_degraded,
    ):
        try:
            saved_review_snapshot = submit_save_frozen_review(
                driver_key=driver_key,
                projection=projection,
                as_of_date=ref_today,
                db_degraded=is_degraded,
                auth_context=ctx,
                session_factory=session_factory,
                async_runner=async_runner,
            )
            st.success(
                f"Saved immutable frozen review #{saved_review_snapshot.snapshot_id} "
                f"for {projection.driver_identity.display_label}."
            )
        except AuthorizationError:
            error_message = (
                "Dispatch Manager authorization is required to save frozen reviews."
            )
            st.error(error_message)
        except ValueError as exc:
            error_message = str(exc)
            st.error(error_message)
        except Exception:
            logger.exception("Failed to save standalone frozen review snapshot.")
            error_message = "Unable to save frozen performance review right now. Please try again shortly."
            st.warning(error_message)

    st.divider()

    # --- B. Create dated private coaching record ---
    st.markdown("**Log 1-on-1 Coaching Record**")
    status_options = [s.value for s in CoachingStatus]
    c_col1, c_col2 = st.columns(2)
    with c_col1:
        coaching_date = st.date_input(
            "Coaching Date (PT)",
            value=ref_today,
            key="coaching_date",
        )
    with c_col2:
        coaching_status_val = str(
            st.selectbox(
                "Status",
                options=status_options,
                index=0,
                key="coaching_status",
            )
        )

    has_follow_up = bool(
        st.checkbox(
            "Set follow-up date",
            value=False,
            key="coaching_has_follow_up",
        )
    )
    follow_up_date: date | None = None
    if has_follow_up:
        follow_up_date = st.date_input(
            "Follow-Up Date (PT)",
            value=coaching_date + timedelta(days=14),
            key="coaching_follow_up_date",
        )

    agreed_objectives = str(
        st.text_area(
            "Agreed Objectives (included in employee 1-on-1 print)",
            value="",
            key="coaching_agreed_objectives",
        )
    )
    manager_notes = str(
        st.text_area(
            "Confidential Manager Notes (Manager-only — excluded from employee print)",
            value="",
            key="coaching_manager_notes",
        )
    )
    attach_snapshot = bool(
        st.checkbox(
            "Attach frozen performance review snapshot for current window",
            value=False,
            key="coaching_attach_review_snapshot",
        )
    )

    if st.button(
        "Save Coaching Record",
        key="coaching_create_submit_btn",
        disabled=is_degraded,
    ):
        try:
            created_coaching, attached_snap = submit_create_coaching_record(
                driver_key=driver_key,
                projection=projection,
                coaching_date=coaching_date,
                agreed_objectives=agreed_objectives,
                manager_notes=manager_notes,
                follow_up_date=follow_up_date,
                status=coaching_status_val,
                attach_review_snapshot=attach_snapshot,
                as_of_date=ref_today,
                db_degraded=is_degraded,
                auth_context=ctx,
                session_factory=session_factory,
                async_runner=async_runner,
            )
            if attached_snap is not None:
                saved_review_snapshot = attached_snap
            success_msg = (
                f"Saved coaching record #{created_coaching.coaching_id} with "
                f"attached frozen review #{attached_snap.snapshot_id}."
                if attached_snap is not None
                else f"Saved coaching record #{created_coaching.coaching_id}."
            )
            st.session_state[COACHING_PENDING_FORM_RESET_KEY] = True
            st.session_state[COACHING_FEEDBACK_SUCCESS_KEY] = success_msg
            st.success(success_msg)
            st.rerun()
        except AuthorizationError:
            error_message = (
                "Dispatch Manager authorization is required to save coaching records."
            )
            st.error(error_message)
        except ValueError as exc:
            error_message = str(exc)
            st.error(error_message)
        except Exception:
            logger.exception("Failed to create coaching record.")
            error_message = "Unable to save coaching record right now. No partial changes were kept."
            st.warning(error_message)

    st.divider()

    # --- C. Historical Coaching Records & Edit Flow ---
    st.markdown(f"**Coaching History ({len(projection.coaching_records)})**")
    if projection.coaching_records:
        st.dataframe(
            build_coaching_history_df(projection.coaching_records),
            width="stretch",
            hide_index=True,
        )
        records_by_id = {
            rec.coaching_id: rec
            for rec in projection.coaching_records
            if rec.coaching_id is not None
        }
        for rec in projection.coaching_records:
            if rec.coaching_id is None:
                continue
            if st.button(
                f"Edit Coaching #{rec.coaching_id} ({rec.coaching_date.isoformat()} · {rec.status.value})",
                key=f"coaching_edit_btn_{rec.coaching_id}",
                disabled=is_degraded,
            ):
                _populate_edit_state(
                    st.session_state,
                    record=rec,
                    driver_key=driver_key,
                )

        active_edit_id = st.session_state.get("coaching_edit_record_id")
        active_edit_driver = st.session_state.get("coaching_edit_driver_key")
        if active_edit_id is not None:
            if active_edit_driver != driver_key or active_edit_id not in records_by_id:
                clear_coaching_edit_state(st.session_state)
            else:
                edit_rec = records_by_id[active_edit_id]
                expected_version = int(
                    st.session_state.get(
                        "coaching_edit_expected_version", edit_rec.version
                    )
                )
                st.markdown(
                    f"**Editing Coaching Record #{edit_rec.coaching_id}** "
                    f"(v{expected_version})"
                )
                e_col1, e_col2 = st.columns(2)
                with e_col1:
                    edit_date = st.date_input(
                        "Edit Coaching Date (PT)",
                        value=edit_rec.coaching_date,
                        key="coaching_edit_date",
                    )
                with e_col2:
                    edit_status_val = str(
                        st.selectbox(
                            "Edit Status",
                            options=status_options,
                            index=status_options.index(edit_rec.status.value),
                            key="coaching_edit_status",
                        )
                    )

                edit_has_follow_up = bool(
                    st.checkbox(
                        "Has follow-up date",
                        value=edit_rec.follow_up_date is not None,
                        key="coaching_edit_has_follow_up",
                    )
                )
                edit_follow_up: date | None = None
                if edit_has_follow_up:
                    edit_follow_up = st.date_input(
                        "Edit Follow-Up Date (PT)",
                        value=(
                            edit_rec.follow_up_date
                            if edit_rec.follow_up_date is not None
                            else edit_date + timedelta(days=14)
                        ),
                        key="coaching_edit_follow_up_date",
                    )

                edit_objectives = str(
                    st.text_area(
                        "Edit Agreed Objectives",
                        value=edit_rec.agreed_objectives,
                        key="coaching_edit_agreed_objectives",
                    )
                )
                edit_notes = str(
                    st.text_area(
                        "Edit Confidential Manager Notes (Manager-only)",
                        value=edit_rec.manager_notes,
                        key="coaching_edit_manager_notes",
                    )
                )

                btn_col1, btn_col2 = st.columns(2)
                with btn_col1:
                    save_edit = st.button(
                        "Save Coaching Changes",
                        key="coaching_edit_save_btn",
                        disabled=is_degraded,
                    )
                with btn_col2:
                    cancel_edit = st.button(
                        "Cancel Edit",
                        key="coaching_edit_cancel_btn",
                    )

                if cancel_edit:
                    st.session_state[COACHING_PENDING_EDIT_RESET_KEY] = True
                    st.rerun()
                elif save_edit:
                    try:
                        updated_coaching = submit_update_coaching_record(
                            coaching_id=int(active_edit_id),
                            expected_version=expected_version,
                            driver_key=driver_key,
                            projection=projection,
                            coaching_date=edit_date,
                            agreed_objectives=edit_objectives,
                            manager_notes=edit_notes,
                            follow_up_date=edit_follow_up,
                            status=edit_status_val,
                            db_degraded=is_degraded,
                            auth_context=ctx,
                            session_factory=session_factory,
                            async_runner=async_runner,
                        )
                        success_msg = (
                            f"Updated coaching record #{updated_coaching.coaching_id} "
                            f"(v{updated_coaching.version})."
                        )
                        st.session_state[COACHING_PENDING_EDIT_RESET_KEY] = True
                        st.session_state[COACHING_FEEDBACK_SUCCESS_KEY] = success_msg
                        st.success(success_msg)
                        st.rerun()
                    except PerformanceConflictError:
                        error_message = (
                            "This coaching record was updated by another session. "
                            "Please reload and try again."
                        )
                        st.error(error_message)
                    except PerformanceNotFoundError:
                        error_message = "Selected coaching record could not be found."
                        st.error(error_message)
                    except AuthorizationError:
                        error_message = "Dispatch Manager authorization is required to update coaching records."
                        st.error(error_message)
                    except ValueError as exc:
                        error_message = str(exc)
                        st.error(error_message)
                    except Exception:
                        logger.exception("Failed to update coaching record.")
                        error_message = "Unable to update coaching record right now. Please try again shortly."
                        st.warning(error_message)
    else:
        clear_coaching_edit_state(st.session_state)
        st.info("No coaching records logged for this driver yet.")

    st.divider()

    # --- D. Historical Immutable Frozen Reviews & Comparison ---
    frozen_summaries = tuple(
        build_frozen_review_summary(s) for s in projection.review_snapshots
    )
    compared_summary: FrozenReviewSummaryDTO | None = None

    st.markdown(f"**Frozen Performance Review History ({len(frozen_summaries)})**")
    if projection.review_snapshots:
        st.dataframe(
            build_frozen_reviews_df(projection.review_snapshots),
            width="stretch",
            hide_index=True,
        )

        snapshots_by_id = {
            s.snapshot_id: s
            for s in projection.review_snapshots
            if s.snapshot_id is not None
        }
        snapshot_ids = list(snapshots_by_id.keys())
        if snapshot_ids:
            summaries_by_id = {
                s.snapshot_id: s for s in frozen_summaries if s.snapshot_id is not None
            }
            if (
                st.session_state.get("coaching_compare_snapshot_id")
                not in snapshots_by_id
            ):
                st.session_state["coaching_compare_snapshot_id"] = snapshot_ids[0]
            selected_snap_id = st.selectbox(
                "Compare Frozen Review Against Current Scorecard",
                options=snapshot_ids,
                index=0,
                format_func=lambda sid: (
                    f"#{sid} · {summaries_by_id[sid].as_of_pt_text} · "
                    f"{summaries_by_id[sid].window_label}"
                ),
                key="coaching_compare_snapshot_id",
            )
            selected_snap = snapshots_by_id[selected_snap_id]
            compared_summary = summaries_by_id[selected_snap_id]
            st.caption(
                f"Comparing immutable snapshot #{selected_snap.snapshot_id} "
                f"(saved by {compared_summary.actor} on {compared_summary.as_of_pt_text}) "
                "against the live scorecard."
            )
            st.dataframe(
                build_frozen_review_comparison_df(selected_snap, projection),
                width="stretch",
                hide_index=True,
            )
    else:
        st.session_state.pop("coaching_compare_snapshot_id", None)
        st.info("No frozen performance reviews saved for this driver yet.")

    return ScorecardCoachingResult(
        driver_key=driver_key,
        state_was_reset=state_was_reset,
        created_coaching=created_coaching,
        updated_coaching=updated_coaching,
        saved_review_snapshot=saved_review_snapshot,
        compared_review_summary=compared_summary,
        frozen_review_summaries=frozen_summaries,
        error_message=error_message,
    )


def load_employee_print_document(
    *,
    driver_key: str,
    projection: DriverScorecardProjection,
    as_of_date: date | None = None,
    review_date: date | None = None,
    db_degraded: bool = False,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> EmployeePrintDocument:
    """Enforces manager auth, degraded-DB guard, and driver binding before generating Task 19 bytes."""
    ctx = require_explicit_manager(auth_context)
    if db_degraded:
        raise RuntimeError(
            "Database connection is degraded; generating employee printouts is disabled."
        )

    active_key = projection.driver_identity.canonical_key
    if driver_key.strip() != active_key:
        raise ValueError(
            "Employee print target is stale and does not match the currently selected driver."
        )

    ref_today = as_of_date if as_of_date is not None else get_hub_today()
    effective_review_date = review_date if review_date is not None else ref_today
    runner = async_runner if async_runner is not None else run_async
    return runner(
        export_employee_print_document(
            projection.driver_identity,
            window=projection.window,
            as_of_date=ref_today,
            review_date=effective_review_date,
            auth_context=ctx,
            session_factory=session_factory,
        )
    )


def render_employee_print_section(
    *,
    projection: DriverScorecardProjection,
    db_degraded: bool = False,
    auth_context: AuthContext | None = None,
    session_factory: SessionFactory | None = None,
    as_of_date: date | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> ScorecardPrintResult | None:
    """Renders Section 6: Employee 1-on-1 Print Preview & One-Click HTML Download (Row 31b)."""
    try:
        ctx = require_explicit_manager(auth_context)
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to preview or download employee 1-on-1 scorecards."
        )
        return None

    is_degraded = bool(db_degraded or st.session_state.get("db_read_error", False))
    driver_key = projection.driver_identity.canonical_key
    preview_state_was_reset = reset_print_preview_state(
        st.session_state,
        driver_key=driver_key,
        window=projection.window,
    )
    ref_today = as_of_date if as_of_date is not None else get_hub_today()

    st.subheader("6. Employee 1-on-1 Print Preview & Download")
    st.caption(
        "Generates a self-contained, employee-safe HTML handout (confidential manager notes, "
        "internal ranks/tiers/floors, raw exception reasons, and other employees' names are excluded). "
        "Open the downloaded HTML file in your browser and choose Print -> Save as PDF to share."
    )

    document: EmployeePrintDocument | None = None
    error_message: str | None = None

    if is_degraded:
        st.warning(
            "Database connection is degraded. Employee 1-on-1 print preview and download are disabled."
        )
    else:
        try:
            document = load_employee_print_document(
                driver_key=driver_key,
                projection=projection,
                as_of_date=ref_today,
                review_date=ref_today,
                db_degraded=False,
                auth_context=ctx,
                session_factory=session_factory,
                async_runner=async_runner,
            )
        except AuthorizationError:
            error_message = "Dispatch Manager authorization is required to generate employee printouts."
            st.error(error_message)
        except ValueError as exc:
            error_message = str(exc)
            st.error(error_message)
        except Exception:
            logger.exception("Failed to generate employee 1-on-1 print document.")
            error_message = "Unable to generate employee 1-on-1 printout right now. Please try again shortly."
            st.warning(error_message)

    controls_disabled = is_degraded or document is None
    p_col1, p_col2 = st.columns(2)
    with p_col1:
        st.download_button(
            "Download 1-on-1 Scorecard (HTML)",
            data=document.html_bytes if document is not None else b"",
            file_name=(
                document.filename
                if document is not None
                else "scorecard_unavailable.html"
            ),
            mime="text/html",
            key="coaching_print_download_btn",
            disabled=controls_disabled,
        )
    with p_col2:
        raw_preview_toggle = bool(
            st.checkbox(
                "Show Inline 1-on-1 Print Preview",
                value=False,
                key=_COACHING_PRINT_PREVIEW_OPEN_KEY,
                disabled=controls_disabled,
            )
        )

    preview_open = raw_preview_toggle and not controls_disabled and document is not None
    if preview_open and document is not None:
        st.caption(
            "Inline preview uses the exact same HTML bytes as the download button. "
            "Use browser Print (Ctrl/Cmd+P) -> Save as PDF after downloading."
        )
        st_components.html(document.html_text, height=700, scrolling=True)

    return ScorecardPrintResult(
        driver_key=driver_key,
        window=projection.window,
        document=document,
        preview_open=preview_open,
        preview_state_was_reset=preview_state_was_reset,
        error_message=error_message,
    )


__all__ = [
    "COACHING_FEEDBACK_SUCCESS_KEY",
    "COACHING_PENDING_EDIT_RESET_KEY",
    "COACHING_PENDING_FORM_RESET_KEY",
    "FrozenReviewSummaryDTO",
    "ScorecardCoachingResult",
    "ScorecardPrintResult",
    "build_coaching_history_df",
    "build_frozen_review_comparison_df",
    "build_frozen_review_summary",
    "build_frozen_reviews_df",
    "clear_coaching_edit_state",
    "clear_coaching_form_inputs",
    "load_employee_print_document",
    "render_employee_print_section",
    "render_scorecard_coaching_section",
    "reset_print_preview_state",
    "reset_transient_coaching_state",
    "run_async",
    "submit_create_coaching_record",
    "submit_save_frozen_review",
    "submit_update_coaching_record",
]
