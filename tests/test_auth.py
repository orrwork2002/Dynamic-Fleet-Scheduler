"""Test Harness 4: Manager Authentication Precedence & SMTP Secret Protection."""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
import os
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
import streamlit as st

from src.auth import (
    DEFAULT_DESIGNATED_MANAGER_EMAILS,
    DEFAULT_MANAGER_PIN,
    _get_manager_auth_config,
    _is_manager_authenticated,
)
from src.database import (
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    ActiveScheduleMetadataORM,
)
from src.email_service import _get_smtp_config, _get_smtp_configuration
import src.schedule_manager as sm_mod
import src.state_persistence as sp_mod
from tests.conftest import AttrDict


def test_manager_auth_config_precedence_secrets_over_env_over_session_over_defaults(
    fake_session_state: AttrDict,
) -> None:
    """Verifies `_get_manager_auth_config` resolves `st.secrets` > `os.getenv` > `st.session_state` > `DEFAULT_*`."""
    # 1. Built-in defaults when nothing is configured
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(os.environ, {}, clear=False),
    ):
        os.environ.pop("DESIGNATED_MANAGER_EMAILS", None)
        os.environ.pop("MANAGER_PIN", None)
        emails, pin = _get_manager_auth_config()
        assert emails == [e.lower() for e in DEFAULT_DESIGNATED_MANAGER_EMAILS]
        assert pin == DEFAULT_MANAGER_PIN

    # 2. Session state overrides defaults when env and secrets are unset
    fake_session_state.designated_manager_emails = ["Session.Admin@Example.com"]
    fake_session_state.manager_access_pin = "111222"
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(os.environ, {}, clear=False),
    ):
        os.environ.pop("DESIGNATED_MANAGER_EMAILS", None)
        os.environ.pop("MANAGER_PIN", None)
        emails, pin = _get_manager_auth_config()
        assert emails == ["session.admin@example.com"]
        assert pin == "111222"

    # 3. Environment variables override pre-populated session_state defaults
    prepopulated = AttrDict(
        designated_manager_emails=list(DEFAULT_DESIGNATED_MANAGER_EMAILS),
        manager_access_pin=DEFAULT_MANAGER_PIN,
    )
    with (
        patch.object(st, "session_state", prepopulated),
        patch.object(st, "secrets", {}),
        patch.dict(
            os.environ,
            {
                "DESIGNATED_MANAGER_EMAILS": "EnvLead1@Example.com, EnvLead2@Example.com",
                "MANAGER_PIN": "654321",
            },
            clear=False,
        ),
    ):
        emails, pin = _get_manager_auth_config()
        assert emails == ["envlead1@example.com", "envlead2@example.com"]
        assert pin == "654321"

    # 4. st.secrets overrides both os.getenv and pre-populated session_state
    with (
        patch.object(st, "session_state", prepopulated),
        patch.object(
            st,
            "secrets",
            {
                "DESIGNATED_MANAGER_EMAILS": ["VaultAdmin@Example.com"],
                "MANAGER_PIN": "999888",
            },
        ),
        patch.dict(
            os.environ,
            {
                "DESIGNATED_MANAGER_EMAILS": "EnvLead1@Example.com",
                "MANAGER_PIN": "654321",
            },
            clear=False,
        ),
    ):
        emails, pin = _get_manager_auth_config()
        assert emails == ["vaultadmin@example.com"]
        assert pin == "999888"


def test_init_session_state_and_is_manager_authenticated(
    fake_session_state: AttrDict,
) -> None:
    """Verifies `_init_session_state` does not shadow `os.getenv`/`st.secrets` and `_is_manager_authenticated` reflects state."""
    fake_session_state.initialized_from_disk = True
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(
            os.environ,
            {
                "DESIGNATED_MANAGER_EMAILS": "ops.director@example.com",
                "MANAGER_PIN": "424242",
            },
            clear=False,
        ),
    ):
        sm_mod._init_session_state()
        assert fake_session_state.designated_manager_emails == ["ops.director@example.com"]
        assert fake_session_state.manager_access_pin == "424242"
        assert _is_manager_authenticated() is False

        fake_session_state.authenticated_manager_email = "ops.director@example.com"
        assert _is_manager_authenticated() is True


@pytest.mark.asyncio
async def test_save_email_settings_never_persists_plaintext_smtp_password_to_db(
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
) -> None:
    """Verifies `_save_email_settings_to_db` strips SMTP passwords before writing JSONB to `active_schedule_metadata` (`id=5`)."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _fake_get_db_session():
        async with session_factory() as session:
            yield session

    fake_session_state.update(
        custom_driver_emails={"Alex": "alex@example.com"},
        vehicle_crew_sizes={"731": 1},
        driver_two_person_qualified={"Alex": True},
        email_dispatch_log=[],
    )
    smtp_with_secret = {
        "host": "smtp.gmail.com",
        "port": 587,
        "user": "dispatch@example.com",
        "password": "top-secret-app-password",
        "from_email": "dispatch@example.com",
    }

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(sp_mod, "init_db", AsyncMock()),
        patch.object(sp_mod, "get_db_session", _fake_get_db_session),
    ):
        await sp_mod._save_email_settings_to_db(smtp_config=smtp_with_secret)
        assert fake_session_state.get("smtp_password") == "top-secret-app-password"
        assert "password" not in fake_session_state["persisted_smtp_config"]

    async with session_factory() as verify_session:
        meta5 = await verify_session.get(ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID)
        assert meta5 is not None
        raw_json_str = meta5.grid_lookup_serialized[PAYLOAD_JSON_KEY]
        assert "top-secret-app-password" not in raw_json_str
        decoded = json.loads(raw_json_str)
        assert "password" not in decoded["smtp_config"]
        assert decoded["smtp_config"]["host"] == "smtp.gmail.com"


def test_get_smtp_config_secret_resolution_order(fake_session_state: AttrDict) -> None:
    """Verifies `_get_smtp_config` resolves `SMTP_PASSWORD` from `st.secrets` > `os.getenv` > ephemeral `st.session_state`."""
    assert _get_smtp_config is _get_smtp_configuration

    fake_session_state.persisted_smtp_config = {
        "host": "smtp.office365.com",
        "port": 587,
        "user": "hub@example.com",
        "password": "legacy-db-password-must-be-ignored",
        "from_email": "hub@example.com",
    }

    # 1. Poisoned password in persisted_smtp_config is ignored
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(os.environ, {}, clear=False),
    ):
        os.environ.pop("SMTP_PASSWORD", None)
        cfg = _get_smtp_config()
        assert cfg["password"] == ""

    # 2. Ephemeral session state password
    fake_session_state.smtp_password = "ephemeral-session-pw"
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(os.environ, {}, clear=False),
    ):
        os.environ.pop("SMTP_PASSWORD", None)
        assert _get_smtp_config()["password"] == "ephemeral-session-pw"

    # 3. Environment variable overrides ephemeral session state
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(os.environ, {"SMTP_PASSWORD": "env-smtp-password"}, clear=False),
    ):
        assert _get_smtp_config()["password"] == "env-smtp-password"

    # 4. st.secrets overrides environment variable and ephemeral session state
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {"SMTP_PASSWORD": "secrets-vault-smtp-pw"}),
        patch.dict(os.environ, {"SMTP_PASSWORD": "env-smtp-password"}, clear=False),
    ):
        assert _get_smtp_config()["password"] == "secrets-vault-smtp-pw"
