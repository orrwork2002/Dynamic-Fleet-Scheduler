"""Manager-only Performance & Rankings router (`src/ui/performance_tab.py`, Row 36a).

Enforces fail-closed server-side `require_explicit_manager(auth_context)` before any DB
read, widget creation, or navigation mutation. Routes the 5 Manager-only performance
destinations inside tab 9 (`📈 Performance & Rankings`), consumes pending navigation
targets strictly BEFORE instantiating `st.radio(..., key="perf_active_subview")` or any
child widget, and namespaces all router state under the `perf_` prefix so
`logout_manager()` / `purge_manager_only_session_keys()` purges it cleanly.

Zero `sqlalchemy`, `src.database`, or store module imports.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from dataclasses import dataclass
from datetime import date
from typing import Any, cast

import streamlit as st

from src.auth import AuthContext, AuthorizationError, require_explicit_manager
from src.models import normalize_driver_name
from src.performance_models import CanonicalDriverIdentity, DateWindow
from src.performance_service import SessionFactory
from src.ui.driver_scorecard_view import render_driver_scorecard_view
from src.ui.performance_exceptions_view import render_performance_exceptions_view
from src.ui.performance_overview_view import render_performance_overview_view
from src.ui.rankings_tab import _render_rankings_tab
from src.ui.samsara_import_view import render_samsara_import_view

logger = logging.getLogger(__name__)

PERFORMANCE_TAB_LABEL: str = "📈 Performance & Rankings"
CALLOUT_STATS_TAB_LABEL: str = "📊 Call-Out & Reliability Stats"

SUBVIEW_HUB_OVERVIEW: str = "Hub Overview"
SUBVIEW_DRIVER_SCORECARDS: str = "Driver Scorecards"
SUBVIEW_PERFORMANCE_EXCEPTIONS: str = "Performance Exceptions"
SUBVIEW_SAMSARA_IMPORTS: str = "Samsara Imports & History"
SUBVIEW_RANKING_CONFIG: str = "Performance & Ranking Config"

PERFORMANCE_SUBVIEWS: tuple[str, ...] = (
    SUBVIEW_HUB_OVERVIEW,
    SUBVIEW_DRIVER_SCORECARDS,
    SUBVIEW_PERFORMANCE_EXCEPTIONS,
    SUBVIEW_SAMSARA_IMPORTS,
    SUBVIEW_RANKING_CONFIG,
)
DEFAULT_PERFORMANCE_SUBVIEW: str = SUBVIEW_HUB_OVERVIEW

PERF_ACTIVE_SUBVIEW_KEY: str = "perf_active_subview"
PERF_PENDING_NAV_TARGET_KEY: str = "perf_pending_nav_target"
PERF_NAV_NOTICE_KEY: str = "perf_nav_notice"

_MAX_DRIVER_KEY_LEN: int = 128
_MAX_SOURCE_LEN: int = 80
_INVALID_NAV_NOTICE: str = "Ignored an invalid or expired navigation link."

_SCORECARD_WINDOW_RESET_KEYS: tuple[str, ...] = (
    "scorecard_date_preset",
    "scorecard_custom_start",
    "scorecard_custom_end",
)

_EXCEPTIONS_WINDOW_RESET_KEYS: tuple[str, ...] = (
    "perf_exc_date_mode",
    "perf_exc_custom_start",
    "perf_exc_custom_end",
)


@dataclass(frozen=True)
class PerformanceNavigationTarget:
    """Validated one-shot navigation target consumed prior to widget instantiation."""

    subview: str
    driver_key: str | None = None
    window: DateWindow | None = None
    source: str | None = None


@dataclass(frozen=True)
class PerformanceTabResult:
    """Structured outcome returned by `render_performance_tab`."""

    active_subview: str
    consumed_target: PerformanceNavigationTarget | None = None
    child_result: Any = None
    db_degraded: bool = False


def _validate_optional_text(
    value: Any,
    *,
    max_len: int,
) -> tuple[bool, str | None]:
    if value is None:
        return True, None
    if not isinstance(value, str):
        return False, None
    cleaned = value.strip()
    if not cleaned:
        return True, None
    if len(cleaned) > max_len or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return False, None
    return True, cleaned


def _validate_optional_driver_key(value: Any) -> tuple[bool, str | None]:
    ok, cleaned = _validate_optional_text(value, max_len=_MAX_DRIVER_KEY_LEN)
    if not ok or cleaned is None:
        return ok, cleaned
    if cleaned.startswith("scheduler:"):
        suffix = cleaned[len("scheduler:") :]
        return (True, cleaned) if suffix and suffix == suffix.strip() else (False, None)
    if cleaned.startswith("archived:"):
        suffix = cleaned[len("archived:") :]
        return (
            (True, cleaned)
            if suffix.isascii() and suffix.isdigit() and int(suffix) >= 1
            else (False, None)
        )
    return False, None


def _validate_optional_window(
    start_raw: Any,
    end_raw: Any,
) -> tuple[bool, DateWindow | None]:
    if start_raw is None and end_raw is None:
        return True, None
    if not isinstance(start_raw, str) or not isinstance(end_raw, str):
        return False, None
    try:
        start_dt = date.fromisoformat(start_raw.strip())
        end_dt = date.fromisoformat(end_raw.strip())
        if start_dt > end_dt:
            return False, None
        return True, DateWindow(start_date=start_dt, end_date=end_dt)
    except ValueError:
        return False, None


def request_performance_navigation(
    session_state: MutableMapping[str, Any],
    *,
    subview: str,
    driver_key: str | None = None,
    window: DateWindow | None = None,
    source: str | None = None,
    auth_context: AuthContext | None = None,
) -> PerformanceNavigationTarget:
    """Queues a validated Manager-only navigation target for pre-widget consumption.

    Enforces `require_explicit_manager(auth_context)` before mutating state and writes
    ONLY to `perf_pending_nav_target` (never mutating instantiated widget keys).
    """
    require_explicit_manager(auth_context)

    clean_subview = subview.strip() if isinstance(subview, str) else ""
    if clean_subview not in PERFORMANCE_SUBVIEWS:
        raise ValueError(f"Unknown performance sub-view: {subview!r}")

    if window is not None and not isinstance(window, DateWindow):
        raise TypeError("window must be a DateWindow or None.")

    driver_ok, clean_driver_key = _validate_optional_driver_key(driver_key)
    if not driver_ok:
        raise ValueError("Invalid driver_key for performance navigation.")

    source_ok, clean_source = _validate_optional_text(source, max_len=_MAX_SOURCE_LEN)
    if not source_ok:
        raise ValueError("Invalid source for performance navigation.")

    session_state[PERF_PENDING_NAV_TARGET_KEY] = {
        "subview": clean_subview,
        "driver_key": clean_driver_key,
        "window_start": window.start_date.isoformat() if window is not None else None,
        "window_end": window.end_date.isoformat() if window is not None else None,
        "source": clean_source,
    }
    return PerformanceNavigationTarget(
        subview=clean_subview,
        driver_key=clean_driver_key,
        window=window,
        source=clean_source,
    )


def resolve_scheduler_scorecard_driver_key(driver_name: str) -> str | None:
    """Resolves a scheduler driver name into its canonical performance scorecard key."""
    normalized = normalize_driver_name(str(driver_name or "")).strip()
    if not normalized:
        return None
    try:
        return CanonicalDriverIdentity.for_scheduler(normalized).canonical_key
    except (TypeError, ValueError):
        return None


def render_manager_scorecard_shortcut_button(
    driver_name: str,
    *,
    source: str,
    button_key: str,
    auth_context: AuthContext | None = None,
    db_degraded: bool = False,
    label: str | None = None,
) -> bool:
    """Renders a Manager-only shortcut button that queues Tab 9 Driver Scorecard navigation."""
    try:
        ctx = require_explicit_manager(auth_context)
    except AuthorizationError:
        return False

    clean_name = str(driver_name or "").strip()
    if not clean_name:
        return False

    canonical_key = resolve_scheduler_scorecard_driver_key(clean_name)
    btn_label = label or f"📈 Open {clean_name}'s Performance Scorecard"
    if st.button(
        btn_label,
        key=button_key,
        disabled=db_degraded,
    ):
        if canonical_key is None:
            st.info("Unable to open a performance scorecard for this driver selection.")
            return False
        try:
            request_performance_navigation(
                cast(MutableMapping[str, Any], st.session_state),
                subview=SUBVIEW_DRIVER_SCORECARDS,
                driver_key=canonical_key,
                source=source,
                auth_context=ctx,
            )
        except AuthorizationError:
            st.error(
                "Dispatch Manager authorization is required to view Performance & Rankings."
            )
            return False
        except ValueError:
            st.info("Unable to open a performance scorecard for this driver selection.")
            return False
        st.success(
            f"Performance Scorecard queued for **{clean_name}** — open the "
            f"**{PERFORMANCE_TAB_LABEL}** tab (Tab 9) to view it."
        )
        return True
    return False


def render_manager_performance_exceptions_shortcut_button(
    *,
    source: str,
    button_key: str,
    auth_context: AuthContext | None = None,
    db_degraded: bool = False,
    label: str | None = None,
) -> bool:
    """Renders a Manager-only shortcut button that queues Tab 9 Performance Exceptions."""
    try:
        ctx = require_explicit_manager(auth_context)
    except AuthorizationError:
        return False

    btn_label = label or "🚨 Open Performance Exceptions"
    if st.button(
        btn_label,
        key=button_key,
        disabled=db_degraded,
    ):
        try:
            request_performance_navigation(
                cast(MutableMapping[str, Any], st.session_state),
                subview=SUBVIEW_PERFORMANCE_EXCEPTIONS,
                source=source,
                auth_context=ctx,
            )
        except AuthorizationError:
            st.error(
                "Dispatch Manager authorization is required to view Performance & Rankings."
            )
            return False
        except ValueError:
            st.info("Unable to open Performance Exceptions right now.")
            return False
        st.success(
            f"Performance Exceptions queued — open the "
            f"**{PERFORMANCE_TAB_LABEL}** tab (Tab 9) to view it."
        )
        return True
    return False


def render_manager_callout_stats_return_cue(
    *,
    auth_context: AuthContext | None = None,
) -> bool:
    """Renders a Manager-only reciprocal cue back to Call-Out & Reliability Stats (Tab 8)."""
    try:
        require_explicit_manager(auth_context)
    except AuthorizationError:
        return False

    st.caption(
        "↩️ Need to log, reclassify, or revert attendance incidents? Switch to the "
        f"**{CALLOUT_STATS_TAB_LABEL}** tab (Tab 8)."
    )
    return True


def consume_pending_performance_navigation(
    session_state: MutableMapping[str, Any],
) -> PerformanceNavigationTarget | None:
    """Consumes `perf_pending_nav_target` strictly BEFORE creating router or child widgets.

    Applies the validated target sub-view to `perf_active_subview`, clears stale scorecard
    selection/window guards when targeting `Driver Scorecards`, and always pops
    `perf_pending_nav_target` so the target is one-shot. Malformed or tampered targets are
    safely discarded without corrupting `perf_active_subview`.
    """
    raw_target = session_state.pop(PERF_PENDING_NAV_TARGET_KEY, None)
    if raw_target is None:
        return None
    if not isinstance(raw_target, Mapping):
        logger.warning("Discarded non-mapping pending performance navigation target.")
        session_state[PERF_NAV_NOTICE_KEY] = _INVALID_NAV_NOTICE
        return None

    raw_subview = raw_target.get("subview")
    clean_subview = raw_subview.strip() if isinstance(raw_subview, str) else ""
    if clean_subview not in PERFORMANCE_SUBVIEWS:
        logger.warning("Discarded invalid pending performance navigation target.")
        session_state[PERF_NAV_NOTICE_KEY] = _INVALID_NAV_NOTICE
        return None

    driver_ok, clean_driver_key = _validate_optional_driver_key(
        raw_target.get("driver_key")
    )
    source_ok, clean_source = _validate_optional_text(
        raw_target.get("source"), max_len=_MAX_SOURCE_LEN
    )
    window_ok, parsed_window = _validate_optional_window(
        raw_target.get("window_start"),
        raw_target.get("window_end"),
    )
    if not driver_ok or not source_ok or not window_ok:
        logger.warning("Discarded malformed pending performance navigation fields.")
        session_state[PERF_NAV_NOTICE_KEY] = _INVALID_NAV_NOTICE
        return None

    target = PerformanceNavigationTarget(
        subview=clean_subview,
        driver_key=clean_driver_key,
        window=parsed_window,
        source=clean_source,
    )

    session_state[PERF_ACTIVE_SUBVIEW_KEY] = target.subview
    if target.subview == SUBVIEW_DRIVER_SCORECARDS:
        if target.driver_key is not None:
            # Allow re-navigating to a driver even if previously requested and changed manually.
            session_state.pop("scorecard_last_requested_driver_key", None)
        if target.window is not None:
            for key in _SCORECARD_WINDOW_RESET_KEYS:
                session_state.pop(key, None)
    elif target.subview == SUBVIEW_PERFORMANCE_EXCEPTIONS:
        if target.driver_key is not None:
            session_state.pop("perf_exc_last_requested_driver_key", None)
        if target.window is not None:
            for key in _EXCEPTIONS_WINDOW_RESET_KEYS:
                session_state.pop(key, None)

    return target


def render_performance_tab(
    *,
    auth_context: AuthContext | None = None,
    db_degraded: bool | None = None,
    session_factory: SessionFactory | None = None,
    as_of_date: date | None = None,
    async_runner: Callable[[Awaitable[Any]], Any] | None = None,
) -> PerformanceTabResult | None:
    """Renders Manager tab 9 (`📈 Performance & Rankings`) and routes its 5 sub-views."""
    try:
        ctx = require_explicit_manager(auth_context)
    except AuthorizationError:
        st.session_state.pop(PERF_PENDING_NAV_TARGET_KEY, None)
        st.error(
            "Dispatch Manager authorization is required to view Performance & Rankings."
        )
        return None

    state = cast(MutableMapping[str, Any], st.session_state)
    consumed_target = consume_pending_performance_navigation(state)
    if state.get(PERF_ACTIVE_SUBVIEW_KEY) not in PERFORMANCE_SUBVIEWS:
        state[PERF_ACTIVE_SUBVIEW_KEY] = DEFAULT_PERFORMANCE_SUBVIEW

    st.header(PERFORMANCE_TAB_LABEL)
    active_subview = str(
        st.radio(
            "Performance Workspace",
            options=list(PERFORMANCE_SUBVIEWS),
            key=PERF_ACTIVE_SUBVIEW_KEY,
            horizontal=True,
            label_visibility="collapsed",
        )
    )

    if consumed_target is not None and consumed_target.source:
        st.caption(f"Opened from {consumed_target.source}.")

    nav_notice = state.pop(PERF_NAV_NOTICE_KEY, None)
    if isinstance(nav_notice, str) and nav_notice:
        st.info(nav_notice)

    is_db_degraded = (
        bool(st.session_state.get("db_read_error", False))
        if db_degraded is None
        else bool(db_degraded)
    )
    if is_db_degraded:
        st.warning(
            "Database connection is currently degraded. Performance & Rankings views "
            "are temporarily unavailable until connectivity is restored."
        )
        return PerformanceTabResult(
            active_subview=active_subview,
            consumed_target=consumed_target,
            child_result=None,
            db_degraded=True,
        )

    child_result: Any = None
    try:
        if active_subview == SUBVIEW_HUB_OVERVIEW:
            overview_result = render_performance_overview_view(
                auth_context=ctx,
                session_factory=session_factory,
                as_of_date=as_of_date,
                async_runner=async_runner,
            )
            if (
                overview_result is not None
                and overview_result.selected_driver_key is not None
            ):
                try:
                    request_performance_navigation(
                        state,
                        subview=SUBVIEW_DRIVER_SCORECARDS,
                        driver_key=overview_result.selected_driver_key,
                        window=overview_result.window,
                        source=SUBVIEW_HUB_OVERVIEW,
                        auth_context=ctx,
                    )
                except ValueError:
                    logger.warning(
                        "Ignored invalid driver_key returned from Hub Overview selection."
                    )
                    st.info(_INVALID_NAV_NOTICE)
                else:
                    st.rerun()
            child_result = overview_result
        elif active_subview == SUBVIEW_DRIVER_SCORECARDS:
            target_driver_key = (
                consumed_target.driver_key
                if consumed_target is not None
                and consumed_target.subview == SUBVIEW_DRIVER_SCORECARDS
                else None
            )
            target_window = (
                consumed_target.window
                if consumed_target is not None
                and consumed_target.subview == SUBVIEW_DRIVER_SCORECARDS
                else None
            )
            child_result = render_driver_scorecard_view(
                selected_driver_key=target_driver_key,
                initial_window=target_window,
                auth_context=ctx,
                session_factory=session_factory,
                as_of_date=as_of_date,
                async_runner=async_runner,
            )
            if (
                target_driver_key is not None
                and child_result is not None
                and child_result.view_model.total_shifts == 0
                and not child_result.projection.is_active_roster
            ):
                st.info(
                    "No active roster profile or performance shifts were found for "
                    "the requested driver in this reporting window."
                )
            render_manager_callout_stats_return_cue(auth_context=ctx)
        elif active_subview == SUBVIEW_PERFORMANCE_EXCEPTIONS:
            target_driver_key = (
                consumed_target.driver_key
                if consumed_target is not None
                and consumed_target.subview == SUBVIEW_PERFORMANCE_EXCEPTIONS
                else None
            )
            target_window = (
                consumed_target.window
                if consumed_target is not None
                and consumed_target.subview == SUBVIEW_PERFORMANCE_EXCEPTIONS
                else None
            )
            child_result = render_performance_exceptions_view(
                selected_driver_key=target_driver_key,
                initial_window=target_window,
                auth_context=ctx,
                session_factory=session_factory,
                as_of_date=as_of_date,
                async_runner=async_runner,
            )
            render_manager_callout_stats_return_cue(auth_context=ctx)
        elif active_subview == SUBVIEW_SAMSARA_IMPORTS:
            child_result = render_samsara_import_view(
                auth_context=ctx,
                session_factory=session_factory,
                as_of_date=as_of_date,
                async_runner=async_runner,
            )
        elif active_subview == SUBVIEW_RANKING_CONFIG:
            _render_rankings_tab(
                auth_context=ctx,
                session_factory=session_factory,
            )
    except AuthorizationError:
        st.error(
            "Dispatch Manager authorization is required to view Performance & Rankings."
        )
        return None
    except Exception:
        logger.exception("Transient error while rendering Performance & Rankings view.")
        st.warning(
            "Unable to load Performance & Rankings right now because the database is "
            "temporarily unavailable. Please retry once connectivity is restored."
        )
        return PerformanceTabResult(
            active_subview=active_subview,
            consumed_target=consumed_target,
            child_result=None,
            db_degraded=True,
        )

    return PerformanceTabResult(
        active_subview=active_subview,
        consumed_target=consumed_target,
        child_result=child_result,
        db_degraded=False,
    )


__all__ = [
    "CALLOUT_STATS_TAB_LABEL",
    "DEFAULT_PERFORMANCE_SUBVIEW",
    "PERFORMANCE_SUBVIEWS",
    "PERFORMANCE_TAB_LABEL",
    "PERF_ACTIVE_SUBVIEW_KEY",
    "PERF_NAV_NOTICE_KEY",
    "PERF_PENDING_NAV_TARGET_KEY",
    "SUBVIEW_DRIVER_SCORECARDS",
    "SUBVIEW_HUB_OVERVIEW",
    "SUBVIEW_PERFORMANCE_EXCEPTIONS",
    "SUBVIEW_RANKING_CONFIG",
    "SUBVIEW_SAMSARA_IMPORTS",
    "PerformanceNavigationTarget",
    "PerformanceTabResult",
    "consume_pending_performance_navigation",
    "render_manager_callout_stats_return_cue",
    "render_manager_performance_exceptions_shortcut_button",
    "render_manager_scorecard_shortcut_button",
    "render_performance_tab",
    "request_performance_navigation",
    "resolve_scheduler_scorecard_driver_key",
]
