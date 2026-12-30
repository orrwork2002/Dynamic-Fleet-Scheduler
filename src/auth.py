"""Role-based access control, fail-closed auth configuration, and session throttling."""

from __future__ import annotations

import hmac
import logging
import math
import os
import threading
import time
from collections.abc import Mapping, MutableMapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal, cast

import streamlit as st
from sqlalchemy.ext.asyncio import AsyncSession

from src import database as _database
from src.auth_store import (
    AuthorizationError,
    DriverPinStatus,
    PasscodeNotConfiguredError,
    PasscodeRecord,
    ensure_app_passcode_seeded,
    get_current_passcode_version,
    get_driver_pin_status,
    reset_driver_pin,
    rotate_app_passcode,
    set_driver_pin_if_unset,
    verify_app_passcode,
    verify_driver_pin,
)
from src.models import normalize_driver_name

logger = logging.getLogger(__name__)

ROLE_UNAUTHENTICATED: Literal["unauthenticated"] = "unauthenticated"
ROLE_DRIVER: Literal["driver"] = "driver"
ROLE_MANAGER: Literal["manager"] = "manager"
AuthRole = Literal["unauthenticated", "driver", "manager"]

DEFAULT_DESIGNATED_MANAGER_EMAILS: list[str] = [
    "fleet.manager@example.com",
    "dispatch.lead@example.com",
]

# Local-only demo credentials used strictly when DEV_DEMO_AUTH=true
DEV_DEMO_MANAGER_CODE: str = "909090"
DEV_DEMO_APP_CODE: str = "fleet-demo"

UNIFORM_AUTH_ERROR: str = (
    "Invalid credentials. Please verify your information and try again."
)

SESSION_MANAGER_EMAIL_KEY: str = "authenticated_manager_email"
SESSION_PASSCODE_VERIFIED_KEY: str = "app_passcode_verified"
SESSION_PASSCODE_VERSION_KEY: str = "app_passcode_version"
SESSION_DRIVER_NAME_KEY: str = "verified_driver_name"
SESSION_DRIVER_PIN_VERSION_KEY: str = "verified_driver_pin_version"
SESSION_AUTH_THROTTLE_KEY: str = "_auth_throttle_state"

AUTH_SESSION_KEYS: tuple[str, ...] = (
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
    SESSION_DRIVER_NAME_KEY,
    SESSION_DRIVER_PIN_VERSION_KEY,
    SESSION_AUTH_THROTTLE_KEY,
)

# Canonical manager-only ranking and quick-log attendance session keys purged on logout (`D-003`)
MANAGER_RANKING_SESSION_KEYS: tuple[str, ...] = (
    "ranking_snapshots",
    "ranking_snapshots_cache",
    "ranking_policy_config",
    "ranking_metric_definitions",
    "driver_ranking_values",
    "driver_rank_overrides",
    "ranking_editor_state",
    "ranking_metrics_editor",
    "ranking_values_editor",
    "ranking_overrides_editor",
    "ranking_csv_import_state",
    "ranking_csv_upload_preview",
    "_iboard_pending_attendance",
    "_iboard_pending_quick_log",
    "_iboard_attendance_dialog_state",
    "quick_log_attendance_state",
    "daily_quick_log_state",
    "stats_daily_quick_log_date",
    "stats_log_callout_category",
    "stats_log_tardy_category",
    "btn_reclassify_excused_toggle",
    "sidebar_use_rank_priority_mode",
    "draft_use_rank_priority_chk",
    "sidebar_enable_schedule_consistency",
    "draft_enable_schedule_consistency_chk",
    "draft_consistency_shadow_result",
)

MANAGER_RANKING_SESSION_KEY_PREFIXES: tuple[str, ...] = (
    "ranking_",
    "_ranking_",
    "draft_consistency_",
    "_draft_consistency_",
    "_iboard_pending_attendance",
    "_iboard_attendance_",
    "quick_log_",
    "_quick_log_",
    "daily_quick_log_",
    "qlog_",
    "btn_qlog_",
    "stats_daily_quick_log_",
    "stats_log_",
    "stats_sched_date_sel_",
    "stats_cal_date_picker_",
    "stats_van_override_",
    "callout_stats_reclassify_",
    "callout_stats_",
)

# Canonical manager-only performance, Samsara import, scorecard, coaching & exception keys (`D-014b`)
MANAGER_PERFORMANCE_SESSION_KEYS: tuple[str, ...] = (
    "performance_overview_cache",
    "performance_scorecard_cache",
    "performance_nav_target_driver",
    "performance_nav_target_view",
    "performance_active_subview",
    "performance_selected_driver",
    "samsara_uploaded_files",
    "samsara_preview_result",
    "samsara_preview_fingerprint",
    "samsara_yellow_ack",
    "scorecard_print_html_bytes",
    "scorecard_print_preview_html",
    "coaching_form_state",
    "perf_exc_form_state",
)

MANAGER_PERFORMANCE_SESSION_KEY_PREFIXES: tuple[str, ...] = (
    "perf_",
    "_perf_",
    "performance_",
    "_performance_",
    "samsara_",
    "_samsara_",
    "scorecard_",
    "_scorecard_",
    "coaching_",
    "_coaching_",
    "perf_exc_",
    "_perf_exc_",
)

MANAGER_RESIDUAL_SESSION_KEYS: tuple[str, ...] = (
    "custom_driver_emails",
    "persisted_smtp_config",
    "email_dispatch_log",
    "designated_manager_emails",
    "manager_access_pin",
    "smtp_password",
    "sidebar_new_app_passcode",
    "sidebar_confirm_app_passcode",
    "mgr_login_pin_input",
    "mgr_login_email_input",
    "ui_smtp_pw",
    "swap_requests",
    "_draft_schedule_saved_at",
    "_iboard_pending_live_edit",
)

MANAGER_RESIDUAL_SESSION_KEY_PREFIXES: tuple[str, ...] = (
    "_iboard_flash_notice::mgr_",
    "_iboard_flash_notice::draft",
    "_iboard_flash_notice::master",
    "_iboard_live_edit_",
    "_iboard_last_event_id::mgr_",
    "_iboard_last_event_id::draft",
    "mgr_",
    "draft_",
    "cp_",
    "rules_",
    "btn_stats_",
    "btn_revert_",
    "ui_smtp_",
    "email_blast_",
    "drv_email_dir_editor_",
    "add_drv_",
    "rem_drv_",
)

MAX_FAILED_ATTEMPTS_BEFORE_LOCKOUT: int = 5
BASE_LOCKOUT_SECONDS: float = 15.0
MAX_LOCKOUT_SECONDS: float = 300.0


class BackgroundAuthContextError(AuthorizationError):
    """
    Raised when auth state is read from `st.session_state` on the background DB thread.
    Streamlit session state only exists on the script thread, so such a read sees an empty
    session and would wrongly refuse (or wrongly allow) the caller. Coroutines run through
    `run_async()` must receive `auth_context` (or a `session_state` snapshot) explicitly.
    """

    def __init__(self) -> None:
        super().__init__(
            "Couldn't confirm your access for this request. Please reload the page and try again."
        )


class AuthConfigurationError(RuntimeError):
    """Raised when required authentication secrets are missing and DEV_DEMO_AUTH is disabled."""


class AuthRateLimitError(PermissionError):
    """Raised when repeated failed authentication attempts trigger per-session backoff."""


@dataclass(slots=True, frozen=True)
class AuthContext:
    """Server-side representation of the caller's authenticated role and verification state."""

    role: AuthRole = ROLE_UNAUTHENTICATED
    passcode_verified: bool = False
    passcode_version: int | None = None
    driver_name: str | None = None
    driver_pin_verified: bool = False
    driver_pin_version: int | None = None
    manager_email: str | None = None

    @property
    def is_unauthenticated(self) -> bool:
        return self.role == ROLE_UNAUTHENTICATED

    @property
    def is_driver(self) -> bool:
        return self.role == ROLE_DRIVER

    @property
    def is_manager(self) -> bool:
        return self.role == ROLE_MANAGER and bool(self.manager_email)

    @property
    def has_app_access(self) -> bool:
        return self.is_manager or (
            self.passcode_verified and self.passcode_version is not None
        )

    @classmethod
    def unauthenticated(cls) -> AuthContext:
        return cls(role=ROLE_UNAUTHENTICATED)

    @classmethod
    def driver(
        cls,
        *,
        passcode_version: int,
        driver_name: str | None = None,
        driver_pin_verified: bool = False,
        driver_pin_version: int | None = None,
    ) -> AuthContext:
        clean_driver = (
            normalize_driver_name(driver_name).strip()
            if driver_name is not None and driver_name.strip()
            else None
        )
        pin_ok = bool(driver_pin_verified and clean_driver)
        return cls(
            role=ROLE_DRIVER,
            passcode_verified=True,
            passcode_version=int(passcode_version),
            driver_name=clean_driver,
            driver_pin_verified=pin_ok,
            driver_pin_version=(
                int(driver_pin_version)
                if (pin_ok and driver_pin_version is not None)
                else None
            ),
        )

    @classmethod
    def manager(
        cls,
        email: str,
        *,
        passcode_version: int | None = None,
    ) -> AuthContext:
        clean_email = email.strip().lower()
        return cls(
            role=ROLE_MANAGER,
            passcode_verified=True,
            passcode_version=passcode_version,
            manager_email=clean_email,
        )


def _resolve_session_state(
    session_state: MutableMapping[str, Any] | None = None,
) -> MutableMapping[str, Any]:
    if session_state is not None:
        return session_state
    bg_thread = _database._bg_loop_thread
    if bg_thread is not None and threading.current_thread() is bg_thread:
        logger.error(
            "Auth state was read from st.session_state on the background DB thread; pass "
            "auth_context (or a session_state snapshot) into the coroutine instead.",
            stack_info=True,
        )
        raise BackgroundAuthContextError()
    return cast(MutableMapping[str, Any], st.session_state)


def _parse_email_list(raw_value: Any) -> list[str]:
    """Normalizes a list, tuple, set, or comma-delimited string of emails into lowercase strings."""
    if isinstance(raw_value, (list, tuple, set)):
        return [str(e).strip().lower() for e in raw_value if str(e).strip()]
    if isinstance(raw_value, str):
        return [e.strip().lower() for e in raw_value.split(",") if e.strip()]
    return []


def _read_secret_value(key: str) -> Any:
    """Reads a configuration key from `st.secrets` first, then `os.getenv` (never `st.session_state`)."""
    try:
        if key in st.secrets:
            return st.secrets[key]
    except (KeyError, FileNotFoundError, AttributeError, RuntimeError) as exc:
        logger.debug("Streamlit secrets unavailable while reading %s: %s", key, exc)
    return os.getenv(key)


def _parse_truthy_flag(raw_value: Any) -> bool:
    if isinstance(raw_value, bool):
        return raw_value
    if raw_value is None:
        return False
    return str(raw_value).strip().lower() in ("1", "true", "yes")


def is_dev_demo_auth_enabled() -> bool:
    """Returns True only when local demo auth fallback is explicitly enabled via `DEV_DEMO_AUTH=true`."""
    return _parse_truthy_flag(_read_secret_value("DEV_DEMO_AUTH"))


def _get_manager_auth_config() -> tuple[list[str], str]:
    """
    Loads the Designated Manager Email allowlist and Manager Access PIN strictly from
    `st.secrets` or environment variables (never from `st.session_state`).

    Fails closed (`([], "")`) when unset unless `DEV_DEMO_AUTH=true` is explicitly enabled.
    """
    emails: list[str] = []
    pin: str = ""

    raw_emails = _read_secret_value("DESIGNATED_MANAGER_EMAILS")
    parsed_emails = _parse_email_list(raw_emails)
    if parsed_emails:
        emails = parsed_emails

    raw_pin = _read_secret_value("MANAGER_PIN")
    if raw_pin is not None and str(raw_pin).strip():
        pin = str(raw_pin).strip()

    if is_dev_demo_auth_enabled():
        if not emails:
            emails = [
                e.strip().lower()
                for e in DEFAULT_DESIGNATED_MANAGER_EMAILS
                if e.strip()
            ]
        if not pin:
            pin = DEV_DEMO_MANAGER_CODE

    return ([e.lower() for e in emails], pin)


def get_initial_app_passcode() -> str | None:
    """
    Resolves the initial shared app entry passcode from `st.secrets` > `os.getenv`.
    Fails closed (`None`) unless `DEV_DEMO_AUTH=true` is explicitly enabled.
    """
    raw_passcode = _read_secret_value("APP_ACCESS_PASSCODE")
    if raw_passcode is not None and str(raw_passcode).strip():
        return str(raw_passcode).strip()
    if is_dev_demo_auth_enabled():
        return DEV_DEMO_APP_CODE
    return None


def _constant_time_email_in_allowlist(
    candidate_email: str, allowlist: list[str]
) -> bool:
    """Checks email allowlist membership without short-circuiting comparisons."""
    candidate_bytes = candidate_email.encode("utf-8")
    matched = False
    for allowed in allowlist:
        if hmac.compare_digest(candidate_bytes, allowed.encode("utf-8")):
            matched = True
    return matched


def _get_throttle_store(
    session_state: MutableMapping[str, Any] | None = None,
) -> dict[str, dict[str, float]]:
    state = _resolve_session_state(session_state)
    raw = state.get(SESSION_AUTH_THROTTLE_KEY)
    if not isinstance(raw, dict):
        raw = {}
        state[SESSION_AUTH_THROTTLE_KEY] = raw
    return raw


def check_auth_rate_limit(
    scope: str,
    *,
    now: float | None = None,
    session_state: MutableMapping[str, Any] | None = None,
) -> None:
    """Raises `AuthRateLimitError` if the caller's session is currently locked out for `scope`."""
    current_time = time.monotonic() if now is None else float(now)
    store = _get_throttle_store(session_state)
    bucket = store.get(scope)
    if not isinstance(bucket, dict):
        return
    locked_until = float(bucket.get("locked_until", 0.0))
    if locked_until > current_time:
        remaining = max(1, math.ceil(locked_until - current_time))
        raise AuthRateLimitError(
            f"Too many failed attempts. Please wait {remaining}s before trying again."
        )


def record_auth_failure(
    scope: str,
    *,
    now: float | None = None,
    session_state: MutableMapping[str, Any] | None = None,
) -> float:
    """Records a failed auth attempt and applies exponential backoff after threshold failures."""
    current_time = time.monotonic() if now is None else float(now)
    store = _get_throttle_store(session_state)
    bucket = store.get(scope)
    if not isinstance(bucket, dict):
        bucket = {"failures": 0.0, "locked_until": 0.0}
    failures = int(bucket.get("failures", 0)) + 1
    locked_until = float(bucket.get("locked_until", 0.0))
    if failures >= MAX_FAILED_ATTEMPTS_BEFORE_LOCKOUT:
        exponent = failures - MAX_FAILED_ATTEMPTS_BEFORE_LOCKOUT
        delay = min(MAX_LOCKOUT_SECONDS, BASE_LOCKOUT_SECONDS * (2**exponent))
        locked_until = current_time + delay
    store[scope] = {"failures": float(failures), "locked_until": locked_until}
    return locked_until


def reset_auth_failures(
    scope: str,
    *,
    session_state: MutableMapping[str, Any] | None = None,
) -> None:
    """Resets failure counters for `scope` after a successful authentication."""
    store = _get_throttle_store(session_state)
    store.pop(scope, None)


def clear_passcode_session(
    *,
    session_state: MutableMapping[str, Any] | None = None,
) -> None:
    """Clears Driver passcode and personal PIN session state (used on passcode kickout)."""
    state = _resolve_session_state(session_state)
    state[SESSION_PASSCODE_VERIFIED_KEY] = False
    state.pop(SESSION_PASSCODE_VERSION_KEY, None)
    state.pop(SESSION_DRIVER_NAME_KEY, None)
    state.pop(SESSION_DRIVER_PIN_VERSION_KEY, None)


def clear_driver_pin_session(
    *,
    session_state: MutableMapping[str, Any] | None = None,
) -> None:
    """Clears only the verified personal Driver PIN identity in session state."""
    state = _resolve_session_state(session_state)
    state.pop(SESSION_DRIVER_NAME_KEY, None)
    state.pop(SESSION_DRIVER_PIN_VERSION_KEY, None)


def snapshot_auth_session_state(
    *,
    session_state: MutableMapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Copies auth-related keys from session state into a plain dict safe on `_bg_loop`."""
    state = _resolve_session_state(session_state)
    return {key: deepcopy(state[key]) for key in AUTH_SESSION_KEYS if key in state}


def sync_auth_session_state(
    snapshot: Mapping[str, Any],
    *,
    session_state: MutableMapping[str, Any] | None = None,
) -> None:
    """Syncs auth-related keys (including removals/throttle updates) back into session state."""
    state = _resolve_session_state(session_state)
    for key in AUTH_SESSION_KEYS:
        if key in snapshot:
            state[key] = deepcopy(snapshot[key])
        else:
            state.pop(key, None)


def get_current_auth_context(
    *,
    session_state: MutableMapping[str, Any] | None = None,
) -> AuthContext:
    """Constructs an `AuthContext` from the current Streamlit session state (fail-closed)."""
    state = _resolve_session_state(session_state)
    raw_passcode_ver = state.get(SESSION_PASSCODE_VERSION_KEY)
    passcode_version: int | None = (
        int(raw_passcode_ver)
        if isinstance(raw_passcode_ver, int)
        and not isinstance(raw_passcode_ver, bool)
        and raw_passcode_ver >= 1
        else None
    )

    raw_mgr_email = state.get(SESSION_MANAGER_EMAIL_KEY)
    if isinstance(raw_mgr_email, str) and raw_mgr_email.strip():
        clean_mgr = raw_mgr_email.strip().lower()
        allowed_emails, expected_pin = _get_manager_auth_config()
        if (
            allowed_emails
            and expected_pin
            and _constant_time_email_in_allowlist(clean_mgr, allowed_emails)
        ):
            return AuthContext.manager(clean_mgr, passcode_version=passcode_version)

    if bool(state.get(SESSION_PASSCODE_VERIFIED_KEY)) and passcode_version is not None:
        raw_drv = state.get(SESSION_DRIVER_NAME_KEY)
        clean_drv = (
            normalize_driver_name(raw_drv).strip()
            if isinstance(raw_drv, str) and raw_drv.strip()
            else None
        )
        raw_pin_ver = state.get(SESSION_DRIVER_PIN_VERSION_KEY)
        pin_version: int | None = (
            int(raw_pin_ver)
            if isinstance(raw_pin_ver, int)
            and not isinstance(raw_pin_ver, bool)
            and raw_pin_ver >= 1
            else None
        )
        return AuthContext.driver(
            passcode_version=passcode_version,
            driver_name=clean_drv,
            driver_pin_verified=bool(clean_drv and pin_version is not None),
            driver_pin_version=pin_version,
        )

    return AuthContext.unauthenticated()


def _is_manager_authenticated(
    auth_context: AuthContext | None = None,
    *,
    session_state: MutableMapping[str, Any] | None = None,
) -> bool:
    """Returns True when the current caller holds an authenticated Dispatch Manager session."""
    ctx = (
        auth_context
        if auth_context is not None
        else get_current_auth_context(session_state=session_state)
    )
    return ctx.is_manager


def require_passcode(
    auth_context: AuthContext | None = None,
    *,
    current_passcode_version: int | None = None,
    session_state: MutableMapping[str, Any] | None = None,
) -> AuthContext:
    """
    Server-side RBAC guard requiring a verified shared app passcode (or Dispatch Manager role).
    When `current_passcode_version` is supplied, immediately kicks out stale Driver sessions.
    """
    ctx = (
        auth_context
        if auth_context is not None
        else get_current_auth_context(session_state=session_state)
    )
    if ctx.is_manager:
        return ctx

    if not ctx.passcode_verified or ctx.passcode_version is None:
        raise AuthorizationError("Shared app access passcode is required.")

    if current_passcode_version is not None and ctx.passcode_version != int(
        current_passcode_version
    ):
        if auth_context is None:
            clear_passcode_session(session_state=session_state)
        raise AuthorizationError(
            "The shared app passcode was rotated. Please re-enter the current passcode."
        )

    return ctx


def require_driver_pin(
    driver_name: str,
    auth_context: AuthContext | None = None,
    *,
    current_passcode_version: int | None = None,
    current_pin_version: int | None = None,
    allow_manager: bool = True,
    session_state: MutableMapping[str, Any] | None = None,
) -> AuthContext:
    """
    Server-side RBAC guard requiring a verified personal Driver PIN matching `driver_name`
    (after passing the shared app passcode gate). Dispatch Managers pass when `allow_manager=True`.
    """
    ctx = require_passcode(
        auth_context,
        current_passcode_version=current_passcode_version,
        session_state=session_state,
    )
    if allow_manager and ctx.is_manager:
        return ctx

    target_driver = normalize_driver_name(str(driver_name or "")).strip()
    if not target_driver:
        raise AuthorizationError("A valid target driver name is required.")

    if not ctx.driver_pin_verified or not ctx.driver_name:
        raise AuthorizationError("Personal Driver PIN verification is required.")

    if not hmac.compare_digest(
        ctx.driver_name.lower().encode("utf-8"),
        target_driver.lower().encode("utf-8"),
    ):
        raise AuthorizationError(
            "Driver PIN session does not match the requested driver."
        )

    if current_pin_version is not None and ctx.driver_pin_version != int(
        current_pin_version
    ):
        if auth_context is None:
            clear_driver_pin_session(session_state=session_state)
        raise AuthorizationError(
            "Your Driver PIN was reset or updated. Please verify again."
        )

    return ctx


def require_manager(
    auth_context: AuthContext | None = None,
    *,
    session_state: MutableMapping[str, Any] | None = None,
) -> AuthContext:
    """Server-side RBAC guard requiring an authenticated Dispatch Manager."""
    ctx = (
        auth_context
        if auth_context is not None
        else get_current_auth_context(session_state=session_state)
    )
    if not ctx.is_manager:
        raise AuthorizationError(
            "Dispatch Manager authorization is required for this action."
        )
    return ctx


def require_explicit_manager(
    auth_context: AuthContext | None,
    *,
    current_passcode_version: int | None = None,
    verify_allowlist: bool = False,
) -> AuthContext:
    """
    Fail-closed server-side RBAC guard requiring an explicit Dispatch Manager `AuthContext`.

    Rejects `auth_context is None` (or non-`AuthContext`) BEFORE any ambient Streamlit
    session lookup so background tasks and new services can never inherit implicit UI state
    (`D-014b`). Delegates role validation to `require_manager(auth_context)` and optionally
    enforces passcode-version freshness and live allowlist membership.
    """
    if auth_context is None or not isinstance(auth_context, AuthContext):
        raise AuthorizationError(
            "Explicit Dispatch Manager auth_context is required for this action."
        )
    ctx = require_manager(auth_context)
    if current_passcode_version is not None and (
        ctx.passcode_version is None
        or ctx.passcode_version != int(current_passcode_version)
    ):
        raise AuthorizationError(
            "Dispatch Manager session has expired or been revoked. Please re-authenticate."
        )
    if verify_allowlist:
        allowed_emails, expected_pin = _get_manager_auth_config()
        if (
            not allowed_emails
            or not expected_pin
            or not ctx.manager_email
            or not _constant_time_email_in_allowlist(
                ctx.manager_email.strip().lower(), allowed_emails
            )
        ):
            raise AuthorizationError(
                "Dispatch Manager credentials are no longer authorized for this action."
            )
    return ctx


MAX_MANAGER_ACTOR_LEN: int = 128
DEFAULT_MANAGER_ACTOR: str = "manager"


def format_manager_actor(auth_context: AuthContext) -> str:
    """Formats a bounded audit-attribution label from an authorized manager `AuthContext`."""
    actor = (auth_context.manager_email or DEFAULT_MANAGER_ACTOR).strip()
    return actor[:MAX_MANAGER_ACTOR_LEN] if actor else DEFAULT_MANAGER_ACTOR


def authenticate_manager(
    email: str,
    pin: str,
    *,
    now: float | None = None,
    session_state: MutableMapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """
    Authenticates a Dispatch Manager using constant-time email and PIN comparison,
    uniform error messages, fail-closed configuration, and per-session backoff.
    Never caches plaintext PINs in `st.session_state`.
    """
    scope = "manager_login"
    try:
        check_auth_rate_limit(scope, now=now, session_state=session_state)
    except AuthRateLimitError as exc:
        return (False, str(exc))

    allowed_emails, expected_pin = _get_manager_auth_config()
    if not allowed_emails or not expected_pin:
        logger.warning(
            "Manager login blocked because DESIGNATED_MANAGER_EMAILS or MANAGER_PIN is unset."
        )
        return (False, UNIFORM_AUTH_ERROR)

    clean_email = str(email or "").strip().lower()
    clean_pin = str(pin or "").strip()

    # Evaluate both checks unconditionally to avoid timing/oracle leaks between email and PIN
    email_ok = bool(clean_email) and _constant_time_email_in_allowlist(
        clean_email, allowed_emails
    )
    pin_ok = bool(clean_pin) and hmac.compare_digest(
        clean_pin.encode("utf-8"),
        expected_pin.encode("utf-8"),
    )

    if not (email_ok and pin_ok):
        record_auth_failure(scope, now=now, session_state=session_state)
        return (False, UNIFORM_AUTH_ERROR)

    reset_auth_failures(scope, session_state=session_state)
    state = _resolve_session_state(session_state)
    state[SESSION_MANAGER_EMAIL_KEY] = clean_email
    # Force next rerun to re-hydrate manager-only datasets from DB
    state["initialized_from_disk"] = False
    # Ensure any legacy plaintext PIN key is purged if present
    state.pop("manager_access_pin", None)
    return (True, clean_email)


def purge_manager_ranking_session_keys(
    session_state: MutableMapping[str, Any] | None = None,
) -> None:
    """Purges all canonical and dynamic manager-only ranking & quick-log keys from `session_state` (`D-003`)."""
    state = _resolve_session_state(session_state)
    for key in MANAGER_RANKING_SESSION_KEYS:
        state.pop(key, None)
    for dynamic_key in [
        k
        for k in list(state.keys())
        if isinstance(k, str) and k.startswith(MANAGER_RANKING_SESSION_KEY_PREFIXES)
    ]:
        state.pop(dynamic_key, None)


def purge_manager_performance_session_keys(
    session_state: MutableMapping[str, Any] | None = None,
) -> None:
    """Purges all manager-only performance, Samsara, scorecard, coaching & exception keys (`D-014b`)."""
    state = _resolve_session_state(session_state)
    for key in MANAGER_PERFORMANCE_SESSION_KEYS:
        state.pop(key, None)
    for dynamic_key in [
        k
        for k in list(state.keys())
        if isinstance(k, str) and k.startswith(MANAGER_PERFORMANCE_SESSION_KEY_PREFIXES)
    ]:
        state.pop(dynamic_key, None)


def purge_manager_only_session_keys(
    session_state: MutableMapping[str, Any] | None = None,
) -> None:
    """Purges all manager-only datasets, secrets, widgets, flash notices, ranking, and performance keys (`D-003`, `D-014b`)."""
    state = _resolve_session_state(session_state)
    for key in MANAGER_RESIDUAL_SESSION_KEYS:
        state.pop(key, None)
    for dynamic_key in [
        k
        for k in list(state.keys())
        if isinstance(k, str)
        and k != "draft_payload"
        and k.startswith(MANAGER_RESIDUAL_SESSION_KEY_PREFIXES)
    ]:
        state.pop(dynamic_key, None)
    purge_manager_ranking_session_keys(state)
    purge_manager_performance_session_keys(state)
    state["draft_payload"] = None
    state["archive_snapshots_map"] = {}
    state["history_records"] = []


def logout_manager(
    *,
    session_state: MutableMapping[str, Any] | None = None,
) -> None:
    """Locks Manager Mode and purges manager-only datasets/secrets from session state."""
    state = _resolve_session_state(session_state)
    state[SESSION_MANAGER_EMAIL_KEY] = None
    for key in (
        "initialized_from_disk",
        "_hydrated_for_manager",
        "_published_schedule_sync_token",
        "_schedule_auto_refreshed_notice",
    ):
        state.pop(key, None)
    purge_manager_only_session_keys(state)
    # Purge any per-driver PIN widget keys (e.g. "<prefix>_drv_pin_verify_<driver>")
    for dynamic_key in [
        k for k in list(state.keys()) if isinstance(k, str) and "_drv_pin_" in k
    ]:
        state.pop(dynamic_key, None)


async def verify_session_passcode_current(
    auth_context: AuthContext | None = None,
    *,
    session: AsyncSession | None = None,
    session_state: MutableMapping[str, Any] | None = None,
) -> AuthContext:
    """
    Verifies that the caller's session still matches the authoritative `passcode_version`
    stored in `app_security_settings`. Fails closed if unseeded (for non-managers).
    """
    ctx = (
        auth_context
        if auth_context is not None
        else get_current_auth_context(session_state=session_state)
    )
    if ctx.is_manager:
        return ctx
    current_version = await get_current_passcode_version(session=session)
    if current_version is None:
        if auth_context is None:
            clear_passcode_session(session_state=session_state)
        raise AuthorizationError("Shared app access passcode is not configured.")
    return require_passcode(
        auth_context,
        current_passcode_version=current_version,
        session_state=session_state,
    )


async def verify_session_driver_pin_current(
    auth_context: AuthContext | None = None,
    *,
    session: AsyncSession | None = None,
    session_state: MutableMapping[str, Any] | None = None,
) -> AuthContext:
    """
    Verifies that a PIN-verified Driver session still matches the authoritative `pin_version`
    in `driver_pins`. A Dispatch Manager reset (clear or replace) bumps that version, so a
    session verified against the old PIN loses its personal-PIN identity here (fail-closed)
    and must verify again. Managers and sessions without a verified Driver PIN return
    unchanged without a database read.
    """
    ctx = (
        auth_context
        if auth_context is not None
        else get_current_auth_context(session_state=session_state)
    )
    if ctx.is_manager or not ctx.driver_pin_verified or not ctx.driver_name:
        return ctx
    try:
        status = await get_driver_pin_status(
            ctx.driver_name,
            require_active_roster=True,
            session=session,
        )
    except AuthorizationError:
        if auth_context is None:
            clear_driver_pin_session(session_state=session_state)
        raise
    if not status.has_pin or status.pin_version is None:
        if auth_context is None:
            clear_driver_pin_session(session_state=session_state)
        raise AuthorizationError(
            "Your Driver PIN was reset or updated. Please verify again."
        )
    return require_driver_pin(
        ctx.driver_name,
        auth_context,
        current_pin_version=status.pin_version,
        session_state=session_state,
    )


async def authenticate_app_passcode(
    candidate: str,
    *,
    session: AsyncSession | None = None,
    now: float | None = None,
    session_state: MutableMapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """
    Verifies a candidate shared app passcode against `app_security_settings`, seeding
    on first boot from `APP_ACCESS_PASSCODE` (fail-closed if unset unless `DEV_DEMO_AUTH=true`).
    """
    scope = "app_passcode"
    try:
        check_auth_rate_limit(scope, now=now, session_state=session_state)
    except AuthRateLimitError as exc:
        return (False, str(exc))

    try:
        await ensure_app_passcode_seeded(get_initial_app_passcode(), session=session)
    except (PasscodeNotConfiguredError, ValueError):
        logger.warning(
            "Shared app passcode gate blocked because APP_ACCESS_PASSCODE is unset or invalid."
        )
        return (False, UNIFORM_AUTH_ERROR)

    is_valid, passcode_version = await verify_app_passcode(candidate, session=session)
    if not is_valid or passcode_version is None:
        record_auth_failure(scope, now=now, session_state=session_state)
        return (False, UNIFORM_AUTH_ERROR)

    reset_auth_failures(scope, session_state=session_state)
    state = _resolve_session_state(session_state)
    state[SESSION_PASSCODE_VERIFIED_KEY] = True
    state[SESSION_PASSCODE_VERSION_KEY] = int(passcode_version)
    return (True, "")


async def rotate_shared_app_passcode(
    new_passcode: str,
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    session_state: MutableMapping[str, Any] | None = None,
) -> PasscodeRecord:
    """
    Manager-only operation that rotates the shared app passcode and increments
    `passcode_version` so active Driver sessions are kicked out on their next interaction.
    """
    ctx = require_manager(auth_context, session_state=session_state)
    record = await rotate_app_passcode(
        new_passcode,
        updated_by=format_manager_actor(ctx),
        session=session,
    )
    if auth_context is None:
        state = _resolve_session_state(session_state)
        if state.get(SESSION_PASSCODE_VERIFIED_KEY):
            state[SESSION_PASSCODE_VERSION_KEY] = record.passcode_version
    return record


async def register_driver_pin(
    driver_name: str,
    pin: str,
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    session_state: MutableMapping[str, Any] | None = None,
) -> DriverPinStatus:
    """
    Allows a passcode-verified driver to self-register their initial 4–6 digit PIN once.
    Refuses overwrite if a PIN is already set (requiring Manager reset).
    """
    await verify_session_passcode_current(
        auth_context,
        session=session,
        session_state=session_state,
    )
    status = await set_driver_pin_if_unset(driver_name, pin, session=session)
    if auth_context is None:
        state = _resolve_session_state(session_state)
        state[SESSION_DRIVER_NAME_KEY] = status.driver_name
        state[SESSION_DRIVER_PIN_VERSION_KEY] = status.pin_version
    return status


async def authenticate_driver_pin(
    driver_name: str,
    pin: str,
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    now: float | None = None,
    session_state: MutableMapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """
    Verifies a driver's personal 4–6 digit PIN after confirming the shared app passcode
    session is still current, applying per-session exponential backoff on failures.
    """
    await verify_session_passcode_current(
        auth_context,
        session=session,
        session_state=session_state,
    )
    canonical = normalize_driver_name(str(driver_name or "")).strip()
    if not canonical:
        return (False, UNIFORM_AUTH_ERROR)

    scope = f"driver_pin:{canonical.lower()}"
    try:
        check_auth_rate_limit(scope, now=now, session_state=session_state)
    except AuthRateLimitError as exc:
        return (False, str(exc))

    is_valid, pin_version = await verify_driver_pin(canonical, pin, session=session)
    if not is_valid or pin_version is None:
        record_auth_failure(scope, now=now, session_state=session_state)
        return (False, UNIFORM_AUTH_ERROR)

    reset_auth_failures(scope, session_state=session_state)
    if auth_context is None:
        state = _resolve_session_state(session_state)
        state[SESSION_DRIVER_NAME_KEY] = canonical
        state[SESSION_DRIVER_PIN_VERSION_KEY] = int(pin_version)
    return (True, "")


async def manager_reset_driver_pin(
    driver_name: str,
    *,
    new_pin: str | None = None,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
    session_state: MutableMapping[str, Any] | None = None,
) -> DriverPinStatus:
    """Manager-only operation that clears or replaces a driver's personal PIN."""
    ctx = require_manager(auth_context, session_state=session_state)
    return await reset_driver_pin(
        driver_name,
        reset_by=format_manager_actor(ctx),
        new_pin=new_pin,
        session=session,
    )
