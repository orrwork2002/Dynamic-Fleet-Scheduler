from __future__ import annotations
import os
from typing import Any, Dict, List, Set, Tuple
import streamlit as st

DEFAULT_DESIGNATED_MANAGER_EMAILS: List[str] = [
    "fleet.manager@example.com",
    "dispatch.lead@example.com",
]

DEFAULT_MANAGER_PIN: str = "123456"

def _parse_email_list(raw_value: Any) -> List[str]:
    """Normalizes a list, tuple, set, or comma-delimited string of emails into lowercase strings."""
    if isinstance(raw_value, (list, tuple, set)):
        return [str(e).strip().lower() for e in raw_value if str(e).strip()]
    if isinstance(raw_value, str):
        return [e.strip().lower() for e in raw_value.split(",") if e.strip()]
    return []


def _get_manager_auth_config() -> Tuple[List[str], str]:
    """
    Loads the Designated Manager Email allowlist and Manager Access PIN from
    `st.secrets`, environment variables, or session overrides, falling back to
    the defaults from `Shift Swapper.txt`.

    Resolution precedence (highest to lowest):
    1. `st.secrets` (`DESIGNATED_MANAGER_EMAILS`, `MANAGER_PIN`)
    2. Environment variables (`DESIGNATED_MANAGER_EMAILS`, `MANAGER_PIN`)
    3. `st.session_state` (`designated_manager_emails`, `manager_access_pin`)
    4. Built-in defaults (`DEFAULT_DESIGNATED_MANAGER_EMAILS`, `DEFAULT_MANAGER_PIN`)
    """
    emails: List[str] = [e.strip().lower() for e in DEFAULT_DESIGNATED_MANAGER_EMAILS if e.strip()]
    pin: str = DEFAULT_MANAGER_PIN

    session_emails = _parse_email_list(st.session_state.get("designated_manager_emails"))
    if session_emails:
        emails = session_emails

    raw_session_pin = st.session_state.get("manager_access_pin")
    if raw_session_pin is not None and str(raw_session_pin).strip():
        pin = str(raw_session_pin).strip()

    env_emails = _parse_email_list(os.getenv("DESIGNATED_MANAGER_EMAILS"))
    if env_emails:
        emails = env_emails

    env_pin = os.getenv("MANAGER_PIN")
    if env_pin is not None and env_pin.strip():
        pin = env_pin.strip()

    try:
        if "DESIGNATED_MANAGER_EMAILS" in st.secrets:
            sec_emails = _parse_email_list(st.secrets["DESIGNATED_MANAGER_EMAILS"])
            if sec_emails:
                emails = sec_emails
        if "MANAGER_PIN" in st.secrets:
            raw_sec_pin = st.secrets["MANAGER_PIN"]
            if raw_sec_pin is not None and str(raw_sec_pin).strip():
                pin = str(raw_sec_pin).strip()
    except Exception:
        pass

    return ([e.lower() for e in emails], pin)

def _is_manager_authenticated() -> bool:
    """Returns True when the current user session has unlocked Manager Mode."""
    return bool(st.session_state.get("authenticated_manager_email"))
