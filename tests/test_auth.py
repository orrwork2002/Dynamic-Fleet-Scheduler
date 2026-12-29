"""Test Harness 4: Fail-Closed Auth, Salted Scrypt Passcode/PIN Store, RBAC & SMTP Secret Protection."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import streamlit as st
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import src.state_persistence as sp_mod
from src.auth import (
    AUTH_SESSION_KEYS,
    DEFAULT_DESIGNATED_MANAGER_EMAILS,
    DEFAULT_MANAGER_ACTOR,
    DEV_DEMO_APP_CODE,
    DEV_DEMO_MANAGER_CODE,
    MAX_FAILED_ATTEMPTS_BEFORE_LOCKOUT,
    MAX_MANAGER_ACTOR_LEN,
    SESSION_AUTH_THROTTLE_KEY,
    SESSION_DRIVER_NAME_KEY,
    SESSION_DRIVER_PIN_VERSION_KEY,
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
    UNIFORM_AUTH_ERROR,
    AuthContext,
    AuthorizationError,
    AuthRateLimitError,
    BackgroundAuthContextError,
    _get_manager_auth_config,
    _is_manager_authenticated,
    authenticate_app_passcode,
    authenticate_driver_pin,
    authenticate_manager,
    check_auth_rate_limit,
    format_manager_actor,
    get_current_auth_context,
    get_initial_app_passcode,
    is_dev_demo_auth_enabled,
    logout_manager,
    manager_reset_driver_pin,
    register_driver_pin,
    require_driver_pin,
    require_explicit_manager,
    require_manager,
    require_passcode,
    rotate_shared_app_passcode,
    snapshot_auth_session_state,
    sync_auth_session_state,
    verify_session_driver_pin_current,
    verify_session_passcode_current,
)
from src.auth_store import (
    CLEARED_DRIVER_PIN_HASH,
    DriverPinAlreadySetError,
    PasscodeNotConfiguredError,
    ensure_app_passcode_seeded,
    get_driver_pin_status,
    hash_secret,
    list_driver_pin_statuses,
    rotate_app_passcode,
    set_driver_pin_if_unset,
    validate_driver_pin_format,
    verify_app_passcode,
    verify_driver_pin,
    verify_secret,
)
from src.database import (
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    ActiveScheduleMetadataORM,
    AppSecuritySettingsORM,
    DriverPinORM,
    DriverProfileORM,
    run_async,
)
from src.email_service import _get_smtp_config, _get_smtp_configuration
from tests.conftest import AttrDict


def test_manager_auth_config_fails_closed_and_ignores_session_state(
    fake_session_state: AttrDict,
) -> None:
    """Verifies fail-closed defaults, `DEV_DEMO_AUTH=true` opt-in, session-state isolation, and `st.secrets` > `os.getenv`."""
    # Poisoned session state must NEVER influence manager auth config
    fake_session_state.designated_manager_emails = ["attacker@evil.example"]
    fake_session_state.manager_access_pin = "000000"

    # 1. Fail closed when secrets & env are unset and DEV_DEMO_AUTH is disabled
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(os.environ, {}, clear=False),
    ):
        os.environ.pop("DESIGNATED_MANAGER_EMAILS", None)
        os.environ.pop("MANAGER_PIN", None)
        os.environ.pop("APP_ACCESS_PASSCODE", None)
        os.environ.pop("DEV_DEMO_AUTH", None)
        assert is_dev_demo_auth_enabled() is False
        assert _get_manager_auth_config() == ([], "")
        assert get_initial_app_passcode() is None

    # 2. Local demo defaults require explicit DEV_DEMO_AUTH=true
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(os.environ, {"DEV_DEMO_AUTH": "true"}, clear=False),
    ):
        os.environ.pop("DESIGNATED_MANAGER_EMAILS", None)
        os.environ.pop("MANAGER_PIN", None)
        os.environ.pop("APP_ACCESS_PASSCODE", None)
        assert is_dev_demo_auth_enabled() is True
        emails, pin = _get_manager_auth_config()
        assert emails == [e.lower() for e in DEFAULT_DESIGNATED_MANAGER_EMAILS]
        assert pin == DEV_DEMO_MANAGER_CODE
        assert get_initial_app_passcode() == DEV_DEMO_APP_CODE

    # 3. Environment variables configure auth cleanly and still ignore session_state
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(
            os.environ,
            {
                "DESIGNATED_MANAGER_EMAILS": "EnvLead1@Example.com, EnvLead2@Example.com",
                "MANAGER_PIN": "654321",
                "APP_ACCESS_PASSCODE": "env-shared-pass",
                "DEV_DEMO_AUTH": "false",
            },
            clear=False,
        ),
    ):
        emails, pin = _get_manager_auth_config()
        assert emails == ["envlead1@example.com", "envlead2@example.com"]
        assert pin == "654321"
        assert get_initial_app_passcode() == "env-shared-pass"

    # 4. st.secrets overrides os.getenv
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(
            st,
            "secrets",
            {
                "DESIGNATED_MANAGER_EMAILS": ["VaultAdmin@Example.com"],
                "MANAGER_PIN": "999888",
                "APP_ACCESS_PASSCODE": "vault-shared-pass",
            },
        ),
        patch.dict(
            os.environ,
            {
                "DESIGNATED_MANAGER_EMAILS": "EnvLead1@Example.com",
                "MANAGER_PIN": "654321",
                "APP_ACCESS_PASSCODE": "env-shared-pass",
            },
            clear=False,
        ),
    ):
        emails, pin = _get_manager_auth_config()
        assert emails == ["vaultadmin@example.com"]
        assert pin == "999888"
        assert get_initial_app_passcode() == "vault-shared-pass"


def test_authenticate_manager_uniform_errors_no_plaintext_pin_and_backoff(
    fake_session_state: AttrDict,
) -> None:
    """Verifies constant-time manager login, uniform error text, zero plaintext PIN caching, and lockout."""
    fake_session_state["manager_access_pin"] = "legacy-leaked-pin"

    # Unconfigured secrets fail closed with uniform error
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(os.environ, {}, clear=False),
    ):
        os.environ.pop("DESIGNATED_MANAGER_EMAILS", None)
        os.environ.pop("MANAGER_PIN", None)
        os.environ.pop("DEV_DEMO_AUTH", None)
        ok, err = authenticate_manager("fleet.manager@example.com", "909090", now=100.0)
        assert ok is False
        assert err == UNIFORM_AUTH_ERROR
        assert _is_manager_authenticated() is False

    # Configured secrets: wrong email and wrong PIN return identical error message
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(
            os.environ,
            {
                "DESIGNATED_MANAGER_EMAILS": "ops.director@example.com",
                "MANAGER_PIN": "424242",
                "DEV_DEMO_AUTH": "false",
            },
            clear=False,
        ),
    ):
        ok1, err1 = authenticate_manager("wrong@example.com", "424242", now=200.0)
        ok2, err2 = authenticate_manager(
            "ops.director@example.com", "000000", now=201.0
        )
        assert ok1 is False and ok2 is False
        assert err1 == err2 == UNIFORM_AUTH_ERROR

        # Exhaust remaining failed attempts up to lockout threshold
        for idx in range(MAX_FAILED_ATTEMPTS_BEFORE_LOCKOUT - 2):
            ok_fail, err_fail = authenticate_manager(
                "ops.director@example.com", "bad-pin", now=202.0 + idx
            )
            assert ok_fail is False
            assert err_fail == UNIFORM_AUTH_ERROR

        # Next attempt is blocked even with the valid PIN while locked out
        with pytest.raises(AuthRateLimitError):
            check_auth_rate_limit("manager_login", now=206.0)
        ok_locked, err_locked = authenticate_manager(
            "ops.director@example.com", "424242", now=206.0
        )
        assert ok_locked is False
        assert "Too many failed attempts" in err_locked

        # After lockout window expires, valid login succeeds and never stores plaintext PIN
        ok_good, mgr_email = authenticate_manager(
            "Ops.Director@Example.com", "424242", now=260.0
        )
        assert ok_good is True
        assert mgr_email == "ops.director@example.com"
        assert (
            fake_session_state[SESSION_MANAGER_EMAIL_KEY] == "ops.director@example.com"
        )
        assert "manager_access_pin" not in fake_session_state
        assert _is_manager_authenticated() is True

        # Spoofing a non-allowlisted email in session_state must fail closed
        fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "spoofed@evil.example"
        assert _is_manager_authenticated() is False

        # Logout clears manager email and purges manager-only session data cleanly
        fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "ops.director@example.com"
        fake_session_state["draft_payload"] = {"block_label": "Private Draft"}
        fake_session_state["custom_driver_emails"] = {"Alex": "alex@example.com"}
        fake_session_state["persisted_smtp_config"] = {"host": "smtp.gmail.com"}
        fake_session_state["smtp_password"] = "ephemeral-secret"
        logout_manager()
        assert _is_manager_authenticated() is False
        assert fake_session_state["draft_payload"] is None
        assert "custom_driver_emails" not in fake_session_state
        assert "persisted_smtp_config" not in fake_session_state
        assert "smtp_password" not in fake_session_state


def test_scrypt_hash_and_verify_secret_salted_and_resilient() -> None:
    """Verifies salted scrypt hashing produces unique digests and rejects malformed inputs safely."""
    h1, s1 = hash_secret("hub-pass-2026")
    h2, s2 = hash_secret("hub-pass-2026")
    assert s1 != s2
    assert h1 != h2
    assert h1.startswith("scrypt$")
    assert verify_secret("hub-pass-2026", h1, s1) is True
    assert verify_secret("wrong-pass", h1, s1) is False
    assert verify_secret("", h1, s1) is False
    assert verify_secret("hub-pass-2026", "not-a-scrypt-hash", s1) is False
    assert verify_secret("hub-pass-2026", h1, "zzzz-not-hex") is False


@pytest.mark.asyncio
async def test_shared_passcode_seed_verify_rotate_and_stale_session_kickout(
    async_db_session: AsyncSession,
    fake_session_state: AttrDict,
) -> None:
    """Verifies fail-closed passcode seeding, rotation incrementing `passcode_version`, and driver kickout."""
    # Unconfigured initial passcode fails closed (including Driver PIN registration/auth)
    with pytest.raises(PasscodeNotConfiguredError):
        await ensure_app_passcode_seeded(None, session=async_db_session)
    with pytest.raises(AuthorizationError, match="not configured"):
        await register_driver_pin(
            "Alex",
            "4829",
            auth_context=AuthContext.driver(passcode_version=1),
            session=async_db_session,
        )
    with pytest.raises(AuthorizationError, match="not configured"):
        await authenticate_driver_pin(
            "Alex",
            "4829",
            auth_context=AuthContext.driver(passcode_version=1),
            session=async_db_session,
        )

    # Seed from env on first authentication
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(
            os.environ,
            {
                "APP_ACCESS_PASSCODE": "fleet-hub-v1",
                "DESIGNATED_MANAGER_EMAILS": "fleet.manager@example.com",
                "MANAGER_PIN": "778899",
                "DEV_DEMO_AUTH": "false",
            },
            clear=False,
        ),
    ):
        ok_bad, msg_bad = await authenticate_app_passcode(
            "wrong-code", session=async_db_session, now=10.0
        )
        assert ok_bad is False
        assert msg_bad == UNIFORM_AUTH_ERROR

        ok_good, msg_good = await authenticate_app_passcode(
            "fleet-hub-v1", session=async_db_session, now=11.0
        )
        assert ok_good is True
        assert msg_good == ""
        assert fake_session_state[SESSION_PASSCODE_VERIFIED_KEY] is True
        assert fake_session_state[SESSION_PASSCODE_VERSION_KEY] == 1
        assert "fleet-hub-v1" not in str(dict(fake_session_state))

        # DB stores salted scrypt hash, never plaintext
        row = await async_db_session.get(AppSecuritySettingsORM, 1)
        assert row is not None
        assert row.passcode_hash.startswith("scrypt$")
        assert "fleet-hub-v1" not in row.passcode_hash
        assert row.passcode_version == 1

        # Active Driver session passes verify_session_passcode_current while version == 1
        ctx_v1 = await verify_session_passcode_current(session=async_db_session)
        assert ctx_v1.is_driver is True
        assert ctx_v1.passcode_version == 1

        # Manager rotates the shared passcode -> passcode_version increments to 2
        mgr_ctx = AuthContext.manager("fleet.manager@example.com")
        rotated = await rotate_shared_app_passcode(
            "fleet-hub-v2",
            auth_context=mgr_ctx,
            session=async_db_session,
        )
        assert rotated.passcode_version == 2
        assert rotated.updated_by == "fleet.manager@example.com"

        # Old passcode fails, new passcode succeeds
        old_ok, ver_old = await verify_app_passcode(
            "fleet-hub-v1", session=async_db_session
        )
        new_ok, ver_new = await verify_app_passcode(
            "fleet-hub-v2", session=async_db_session
        )
        assert old_ok is False and ver_old == 2
        assert new_ok is True and ver_new == 2

        # Existing Driver session holding passcode_version=1 is immediately kicked out on next check
        with pytest.raises(AuthorizationError, match="rotated"):
            await verify_session_passcode_current(session=async_db_session)
        assert fake_session_state[SESSION_PASSCODE_VERIFIED_KEY] is False
        assert SESSION_PASSCODE_VERSION_KEY not in fake_session_state


@pytest.mark.asyncio
async def test_driver_pin_self_setup_duplicate_refusal_concurrency_and_manager_reset(
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
) -> None:
    """Verifies Driver PIN format validation, duplicate/concurrent overwrite refusal, and manager reset."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    async with session_factory() as seed_session:
        await ensure_app_passcode_seeded("hub-v1-pass", session=seed_session)
        seed_session.add_all(
            [
                DriverProfileORM(name="Alex", shift_type="Morning", status="Active"),
                DriverProfileORM(name="Casey", shift_type="Afternoon", status="Active"),
            ]
        )
        await seed_session.commit()

    driver_ctx = AuthContext.driver(passcode_version=1)
    mgr_ctx = AuthContext.manager("fleet.manager@example.com")

    async with session_factory() as session:
        # Invalid PIN formats rejected
        for bad_pin in ("123", "1234567", "abcd", "12a4", ""):
            with pytest.raises(ValueError, match="4 to 6 digits"):
                await register_driver_pin(
                    "Alex", bad_pin, auth_context=driver_ctx, session=session
                )

        # First self-registration succeeds
        status = await register_driver_pin(
            "Alex", "4829", auth_context=driver_ctx, session=session
        )
        assert status.driver_name == "Alex"
        assert status.has_pin is True
        assert status.pin_version == 1
        await session.commit()

        # Hash stored salted, never plaintext
        pin_row = await session.get(DriverPinORM, "Alex")
        assert pin_row is not None
        assert pin_row.pin_hash.startswith("scrypt$")
        assert "4829" not in pin_row.pin_hash

        # Duplicate self-registration MUST fail (even with different case/alias)
        with pytest.raises(DriverPinAlreadySetError):
            await register_driver_pin(
                "alex", "7391", auth_context=driver_ctx, session=session
            )

        # Verify correct vs wrong PIN
        ok_good, ver_good = await verify_driver_pin("Alex", "4829", session=session)
        ok_bad, ver_bad = await verify_driver_pin("Alex", "0000", session=session)
        assert ok_good is True and ver_good == 1
        assert ok_bad is False and ver_bad == 1

        # Driver PIN authentication enforces per-session backoff on wrong attempts
        fake_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        fake_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
        with patch.object(st, "session_state", fake_session_state):
            for idx in range(MAX_FAILED_ATTEMPTS_BEFORE_LOCKOUT):
                ok_attempt, err_attempt = await authenticate_driver_pin(
                    "Alex", "1111", session=session, now=500.0 + idx
                )
                assert ok_attempt is False
                assert err_attempt == UNIFORM_AUTH_ERROR
            ok_locked, err_locked = await authenticate_driver_pin(
                "Alex", "4829", session=session, now=506.0
            )
            assert ok_locked is False
            assert "Too many failed attempts" in err_locked

            # Succeeds after lockout expires and stores only driver name + pin_version (no plaintext PIN)
            ok_pass, err_pass = await authenticate_driver_pin(
                "Alex", "4829", session=session, now=600.0
            )
            assert ok_pass is True
            assert err_pass == ""
            assert fake_session_state[SESSION_DRIVER_NAME_KEY] == "Alex"
            assert fake_session_state[SESSION_DRIVER_PIN_VERSION_KEY] == 1
            assert "4829" not in str(dict(fake_session_state))

        # Manager resets Alex's PIN (clear mode) -> driver can self-register a new PIN
        cleared = await manager_reset_driver_pin(
            "Alex", auth_context=mgr_ctx, session=session
        )
        assert cleared.has_pin is False
        assert cleared.reset_by == "fleet.manager@example.com"
        await session.commit()

        after_clear = await get_driver_pin_status("Alex", session=session)
        assert after_clear.has_pin is False
        assert after_clear.pin_version is None
        assert after_clear.reset_by == "fleet.manager@example.com"

        # The clear keeps the row (so versions never repeat) but nothing can verify against it
        cleared_row = await session.get(DriverPinORM, "Alex")
        assert cleared_row is not None
        assert cleared_row.pin_hash == CLEARED_DRIVER_PIN_HASH
        assert cleared_row.pin_version == 2
        assert await verify_driver_pin("Alex", "4829", session=session) == (False, None)
        assert all(
            s.driver_name != "Alex"
            for s in await list_driver_pin_statuses(session=session)
        )

        re_reg = await register_driver_pin(
            "Alex", "7351", auth_context=driver_ctx, session=session
        )
        assert re_reg.has_pin is True
        # Continues the version sequence (1 -> cleared 2 -> re-registered 3) instead of
        # restarting at 1, so a session verified with the pre-clear PIN can never match it.
        assert re_reg.pin_version == 3
        assert re_reg.reset_by is None
        await session.commit()
        assert await verify_driver_pin("Alex", "4829", session=session) == (False, 3)
        assert await verify_driver_pin("Alex", "7351", session=session) == (True, 3)

        # A second self-registration over the re-registered PIN is still refused
        with pytest.raises(DriverPinAlreadySetError):
            await register_driver_pin(
                "Alex", "5924", auth_context=driver_ctx, session=session
            )

        # Manager resets Alex's PIN with a replacement PIN -> pin_version increments to 4
        replaced = await manager_reset_driver_pin(
            "Alex", new_pin="6420", auth_context=mgr_ctx, session=session
        )
        assert replaced.has_pin is True
        assert replaced.pin_version == 4
        await session.commit()

        # Old pin_version=1 session is now rejected by require_driver_pin
        stale_driver_ctx = AuthContext.driver(
            passcode_version=1,
            driver_name="Alex",
            driver_pin_verified=True,
            driver_pin_version=1,
        )
        with pytest.raises(AuthorizationError, match="reset or updated"):
            require_driver_pin("Alex", stale_driver_ctx, current_pin_version=4)

    # Concurrent first-time self-setup race: exactly one succeeds and one raises DriverPinAlreadySetError
    async def _attempt_set(pin_val: str) -> str:
        async with session_factory() as race_session:
            try:
                await set_driver_pin_if_unset("Casey", pin_val, session=race_session)
                await race_session.commit()
                return "created"
            except DriverPinAlreadySetError:
                await race_session.rollback()
                return "already_set"

    outcomes = await asyncio.gather(_attempt_set("4829"), _attempt_set("7391"))
    assert sorted(outcomes) == ["already_set", "created"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reset_kind",
    ["clear_only", "clear_then_reregister", "replace_with_new_pin"],
)
async def test_verify_session_driver_pin_current_ends_session_after_manager_reset(
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
    reset_kind: str,
) -> None:
    """
    A Driver PIN session verified before a Manager reset loses its PIN identity on the next
    check, including after the driver has already re-registered a new PIN (which used to
    restart at pin_version=1 and match the stale session). The passcode session survives.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    mgr_ctx = AuthContext.manager("fleet.manager@example.com")

    async with session_factory() as session:
        await ensure_app_passcode_seeded("hub-v1-pass", session=session)
        session.add(
            DriverProfileORM(name="Alex", shift_type="Morning", status="Active")
        )
        await session.flush()
        await set_driver_pin_if_unset("Alex", "4829", session=session)
        await session.commit()

        fake_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        fake_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
        with patch.object(st, "session_state", fake_session_state):
            ok, err = await authenticate_driver_pin("Alex", "4829", session=session)
            assert (ok, err) == (True, "")
            assert fake_session_state[SESSION_DRIVER_PIN_VERSION_KEY] == 1

            # Before any reset the PIN session is current and stays in place
            ctx = await verify_session_driver_pin_current(session=session)
            assert ctx.driver_pin_verified is True
            assert fake_session_state[SESSION_DRIVER_NAME_KEY] == "Alex"

            if reset_kind == "replace_with_new_pin":
                await manager_reset_driver_pin(
                    "Alex", new_pin="6420", auth_context=mgr_ctx, session=session
                )
            else:
                await manager_reset_driver_pin(
                    "Alex", auth_context=mgr_ctx, session=session
                )
                if reset_kind == "clear_then_reregister":
                    await set_driver_pin_if_unset("Alex", "7351", session=session)
            await session.commit()

            with pytest.raises(AuthorizationError, match="reset or updated"):
                await verify_session_driver_pin_current(session=session)

            assert SESSION_DRIVER_NAME_KEY not in fake_session_state
            assert SESSION_DRIVER_PIN_VERSION_KEY not in fake_session_state
            assert fake_session_state[SESSION_PASSCODE_VERIFIED_KEY] is True
            assert fake_session_state[SESSION_PASSCODE_VERSION_KEY] == 1
            assert get_current_auth_context().driver_pin_verified is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "ctx"),
    [
        ("manager", AuthContext.manager("fleet.manager@example.com")),
        ("driver_without_pin", AuthContext.driver(passcode_version=1)),
        ("unauthenticated", AuthContext.unauthenticated()),
    ],
)
async def test_verify_session_driver_pin_current_skips_db_without_a_pin_session(
    label: str,
    ctx: AuthContext,
) -> None:
    """Callers without a verified Driver PIN pass through unchanged and never touch the database."""
    with patch("src.auth.get_driver_pin_status", new=AsyncMock()) as status_mock:
        assert await verify_session_driver_pin_current(ctx) == ctx
    status_mock.assert_not_called()


@pytest.mark.parametrize(
    ("role_label", "ctx", "expected_allowed"),
    [
        ("unauthenticated", AuthContext.unauthenticated(), False),
        ("driver_stale_version", AuthContext.driver(passcode_version=1), False),
        ("driver_current_version", AuthContext.driver(passcode_version=2), True),
        ("manager", AuthContext.manager("fleet.manager@example.com"), True),
    ],
)
def test_require_passcode_role_matrix(
    role_label: str,
    ctx: AuthContext,
    expected_allowed: bool,
) -> None:
    """Parameterized allowed + denied checks for `require_passcode` across all 3 roles."""
    if expected_allowed:
        resolved = require_passcode(ctx, current_passcode_version=2)
        assert resolved == ctx
    else:
        with pytest.raises(AuthorizationError):
            require_passcode(ctx, current_passcode_version=2)


@pytest.mark.parametrize(
    ("role_label", "ctx", "target_driver", "expected_allowed"),
    [
        ("unauthenticated", AuthContext.unauthenticated(), "Alex", False),
        ("driver_no_pin", AuthContext.driver(passcode_version=2), "Alex", False),
        (
            "driver_other_pin",
            AuthContext.driver(
                passcode_version=2,
                driver_name="Taylor",
                driver_pin_verified=True,
                driver_pin_version=1,
            ),
            "Alex",
            False,
        ),
        (
            "driver_own_pin",
            AuthContext.driver(
                passcode_version=2,
                driver_name="Alex",
                driver_pin_verified=True,
                driver_pin_version=1,
            ),
            "Alex",
            True,
        ),
        ("manager", AuthContext.manager("fleet.manager@example.com"), "Alex", True),
    ],
)
def test_require_driver_pin_role_matrix(
    role_label: str,
    ctx: AuthContext,
    target_driver: str,
    expected_allowed: bool,
) -> None:
    """Parameterized allowed + denied checks for `require_driver_pin` across all 3 roles."""
    if expected_allowed:
        resolved = require_driver_pin(
            target_driver, ctx, current_passcode_version=2, current_pin_version=1
        )
        assert resolved == ctx
    else:
        with pytest.raises(AuthorizationError):
            require_driver_pin(
                target_driver, ctx, current_passcode_version=2, current_pin_version=1
            )


@pytest.mark.parametrize(
    ("role_label", "ctx", "expected_allowed"),
    [
        ("unauthenticated", AuthContext.unauthenticated(), False),
        (
            "driver",
            AuthContext.driver(
                passcode_version=2,
                driver_name="Alex",
                driver_pin_verified=True,
                driver_pin_version=1,
            ),
            False,
        ),
        ("manager", AuthContext.manager("fleet.manager@example.com"), True),
    ],
)
@pytest.mark.asyncio
async def test_manager_only_auth_actions_role_matrix(
    role_label: str,
    ctx: AuthContext,
    expected_allowed: bool,
    async_db_session: AsyncSession,
) -> None:
    """Parameterized allowed + denied checks for `require_manager`, passcode rotation, and PIN reset."""
    await ensure_app_passcode_seeded("seed-pass-1", session=async_db_session)
    await rotate_app_passcode(
        "seed-pass-2", updated_by="system", session=async_db_session
    )
    async_db_session.add(
        DriverProfileORM(name="Alex", shift_type="Morning", status="Active")
    )
    await async_db_session.flush()
    await set_driver_pin_if_unset("Alex", "4829", session=async_db_session)

    if expected_allowed:
        assert require_manager(ctx) == ctx
        rot = await rotate_shared_app_passcode(
            "seed-pass-3", auth_context=ctx, session=async_db_session
        )
        assert rot.passcode_version == 3
        rst = await manager_reset_driver_pin(
            "Alex", auth_context=ctx, session=async_db_session
        )
        assert rst.has_pin is False
    else:
        with pytest.raises(AuthorizationError):
            require_manager(ctx)
        with pytest.raises(AuthorizationError):
            await rotate_shared_app_passcode(
                "hijack-pass", auth_context=ctx, session=async_db_session
            )
        with pytest.raises(AuthorizationError):
            await manager_reset_driver_pin(
                "Alex", auth_context=ctx, session=async_db_session
            )


def test_get_current_auth_context_and_is_manager_authenticated_from_session_state(
    fake_session_state: AttrDict,
) -> None:
    """Verifies session-state hydration into `AuthContext` for Unauthenticated, Driver, and Manager roles."""
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(
            os.environ,
            {
                "DESIGNATED_MANAGER_EMAILS": "ops.director@example.com",
                "MANAGER_PIN": "424242",
                "DEV_DEMO_AUTH": "false",
            },
            clear=False,
        ),
    ):
        assert get_current_auth_context().is_unauthenticated is True
        assert _is_manager_authenticated() is False

        fake_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        fake_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
        drv_ctx = get_current_auth_context()
        assert drv_ctx.is_driver is True
        assert drv_ctx.passcode_version == 1
        assert _is_manager_authenticated() is False

        fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "ops.director@example.com"
        mgr_ctx = get_current_auth_context()
        assert mgr_ctx.is_manager is True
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
        vehicle_crew_sizes={"102": 1},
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
        saved = await sp_mod._save_email_settings_to_db(
            smtp_config=smtp_with_secret,
            auth_context=AuthContext.manager("fleet.manager@example.com"),
        )
        assert "password" not in saved["smtp_config"]
        assert saved["smtp_config"]["host"] == "smtp.gmail.com"
        # Async DB coroutine must not mutate st.session_state on the DB thread
        assert "smtp_password" not in fake_session_state
        assert "persisted_smtp_config" not in fake_session_state

    async with session_factory() as verify_session:
        meta5 = await verify_session.get(
            ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID
        )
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


def test_background_thread_auth_read_without_context_is_refused(
    fake_session_state: AttrDict,
) -> None:
    """
    `st.session_state` only exists on Streamlit's script thread, so a coroutine on the
    background DB loop that resolves auth from it sees an empty session in the real app
    (a Manager on the Call-Out Stats tab got "Shared app access passcode is required.").
    The patched test session is visible from every thread, so without this guard such a
    bug passes in tests; the guard makes it fail loudly instead.
    """
    fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"

    async def _resolve_from_session() -> AuthContext:
        return require_manager()

    async def _resolve_from_snapshot(snapshot: dict[str, object]) -> AuthContext:
        return require_manager(session_state=snapshot)

    async def _use_passed_context(ctx: AuthContext) -> AuthContext:
        return require_manager(ctx)

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(
            os.environ,
            {
                "DESIGNATED_MANAGER_EMAILS": "fleet.manager@example.com",
                "MANAGER_PIN": "135790",
            },
            clear=False,
        ),
    ):
        # Script thread: reading session state is correct and still works
        mgr_ctx = require_manager()
        assert mgr_ctx.is_manager

        # Background DB thread: an implicit session read is refused, never silently empty
        with pytest.raises(BackgroundAuthContextError):
            run_async(_resolve_from_session())
        assert issubclass(BackgroundAuthContextError, AuthorizationError)

        # Passing the caller's context (or a snapshot) into the coroutine works
        assert run_async(_use_passed_context(mgr_ctx)) == mgr_ctx
        assert run_async(_resolve_from_snapshot(dict(fake_session_state))).is_manager


def test_non_ascii_compare_digest_for_manager_and_driver_names(
    fake_session_state: AttrDict,
) -> None:
    """UTF-8 byte encoding ensures non-ASCII emails, PINs, and driver names never raise `TypeError`."""
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(
            os.environ,
            {
                "DESIGNATED_MANAGER_EMAILS": "josé.ops@example.com, renée@example.com",
                "MANAGER_PIN": "pín-4242",
                "DEV_DEMO_AUTH": "false",
            },
            clear=False,
        ),
    ):
        ok_bad_pin, err_bad = authenticate_manager(
            "josé.ops@example.com", "wröng-pin", now=10.0
        )
        assert (ok_bad_pin, err_bad) == (False, UNIFORM_AUTH_ERROR)

        ok_bad_email, err_bad_email = authenticate_manager(
            "nôt.allowed@example.com", "pín-4242", now=11.0
        )
        assert (ok_bad_email, err_bad_email) == (False, UNIFORM_AUTH_ERROR)

        ok_good, mgr_email = authenticate_manager(
            "JOSÉ.OPS@example.com", "pín-4242", now=12.0
        )
        assert ok_good is True
        assert mgr_email == "josé.ops@example.com"
        assert get_current_auth_context().is_manager is True

    # Non-ASCII driver names in require_driver_pin() compare cleanly without TypeError
    jose_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name="José",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    assert (
        require_driver_pin(
            "josé", jose_ctx, current_passcode_version=1, current_pin_version=1
        )
        == jose_ctx
    )
    with pytest.raises(AuthorizationError, match="does not match"):
        require_driver_pin(
            "Renée", jose_ctx, current_passcode_version=1, current_pin_version=1
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_env_passcode", ["ab", "x" * 129])
async def test_authenticate_app_passcode_malformed_env_length_fails_closed(
    async_db_session: AsyncSession,
    fake_session_state: AttrDict,
    bad_env_passcode: str,
) -> None:
    """Malformed initial `APP_ACCESS_PASSCODE` lengths fail closed with `UNIFORM_AUTH_ERROR` instead of raising."""
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(
            os.environ,
            {
                "APP_ACCESS_PASSCODE": bad_env_passcode,
                "DEV_DEMO_AUTH": "false",
            },
            clear=False,
        ),
    ):
        ok, msg = await authenticate_app_passcode(
            bad_env_passcode, session=async_db_session, now=1.0
        )
        assert (ok, msg) == (False, UNIFORM_AUTH_ERROR)
        assert fake_session_state.get(SESSION_PASSCODE_VERIFIED_KEY) is not True


def test_authenticate_manager_resets_hydration_and_logout_purges_all_secret_keys(
    fake_session_state: AttrDict,
) -> None:
    """Manager login resets `initialized_from_disk`; logout purges secret widget keys, `swap_requests`, and hydration flags."""
    fake_session_state["initialized_from_disk"] = True
    fake_session_state["fleet"] = ["101"]

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(
            os.environ,
            {
                "DESIGNATED_MANAGER_EMAILS": "ops.lead@example.com",
                "MANAGER_PIN": "556677",
                "DEV_DEMO_AUTH": "false",
            },
            clear=False,
        ),
    ):
        ok, email = authenticate_manager("ops.lead@example.com", "556677", now=100.0)
        assert (ok, email) == (True, "ops.lead@example.com")
        assert fake_session_state["initialized_from_disk"] is False

        # Populate manager datasets, swap_requests, hydration flags, and secret widget keys
        fake_session_state.update(
            {
                "initialized_from_disk": True,
                "_hydrated_for_manager": True,
                "draft_payload": {"block_label": "Secret Draft"},
                "archive_snapshots_map": {"rec-1": {"data": 1}},
                "history_records": ["rec-1"],
                "swap_requests": [{"id": "s1", "notes": "Private PTO note"}],
                "custom_driver_emails": {"Alex": "alex@example.com"},
                "persisted_smtp_config": {"host": "smtp.gmail.com"},
                "email_dispatch_log": [{"status": "sent"}],
                "designated_manager_emails": ["ops.lead@example.com"],
                "manager_access_pin": "556677",
                "smtp_password": "secret-smtp-password",
                "sidebar_new_app_passcode": "new-pass-123",
                "sidebar_confirm_app_passcode": "new-pass-123",
                "mgr_login_pin_input": "556677",
                "ui_smtp_pw": "typed-smtp-pw",
                "indiv_drv_pin_verify_Alex": "4829",
                "swap_drv_pin_setup_Taylor": "1234",
                "swap_drv_pin_setup_confirm_Taylor": "1234",
            }
        )

        logout_manager()

        assert fake_session_state[SESSION_MANAGER_EMAIL_KEY] is None
        assert fake_session_state["draft_payload"] is None
        assert fake_session_state["archive_snapshots_map"] == {}
        assert fake_session_state["history_records"] == []
        for purged_key in (
            "custom_driver_emails",
            "persisted_smtp_config",
            "email_dispatch_log",
            "designated_manager_emails",
            "manager_access_pin",
            "smtp_password",
            "sidebar_new_app_passcode",
            "sidebar_confirm_app_passcode",
            "mgr_login_pin_input",
            "ui_smtp_pw",
            "swap_requests",
            "initialized_from_disk",
            "_hydrated_for_manager",
            "indiv_drv_pin_verify_Alex",
            "swap_drv_pin_setup_Taylor",
            "swap_drv_pin_setup_confirm_Taylor",
        ):
            assert purged_key not in fake_session_state, (
                f"{purged_key} was not purged by logout_manager()"
            )
        # Unrelated operational key left intact
        assert fake_session_state["fleet"] == ["101"]


def test_shared_auth_session_snapshot_and_sync_helpers(
    fake_session_state: AttrDict,
) -> None:
    """`snapshot_auth_session_state` / `sync_auth_session_state` deep-copy only `AUTH_SESSION_KEYS` and sync removals."""
    fake_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    fake_session_state[SESSION_PASSCODE_VERSION_KEY] = 2
    fake_session_state[SESSION_DRIVER_NAME_KEY] = "Alex"
    fake_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
    fake_session_state[SESSION_AUTH_THROTTLE_KEY] = {
        "app_passcode": {"failures": 1.0, "locked_until": 0.0}
    }
    fake_session_state["unrelated_ui_key"] = "keep-me"

    with patch.object(st, "session_state", fake_session_state):
        snap = snapshot_auth_session_state()
        assert set(snap.keys()).issubset(set(AUTH_SESSION_KEYS))
        assert "unrelated_ui_key" not in snap

        # Mutating nested throttle state in snapshot does not mutate st.session_state until synced
        snap[SESSION_AUTH_THROTTLE_KEY]["app_passcode"]["failures"] = 3.0
        assert (
            fake_session_state[SESSION_AUTH_THROTTLE_KEY]["app_passcode"]["failures"]
            == 1.0
        )

        # Simulate background auth coroutine clearing Driver PIN and updating throttle
        snap.pop(SESSION_DRIVER_NAME_KEY)
        snap.pop(SESSION_DRIVER_PIN_VERSION_KEY)
        snap[SESSION_PASSCODE_VERSION_KEY] = 3

        sync_auth_session_state(snap)

        assert fake_session_state[SESSION_PASSCODE_VERSION_KEY] == 3
        assert (
            fake_session_state[SESSION_AUTH_THROTTLE_KEY]["app_passcode"]["failures"]
            == 3.0
        )
        assert SESSION_DRIVER_NAME_KEY not in fake_session_state
        assert SESSION_DRIVER_PIN_VERSION_KEY not in fake_session_state
        assert fake_session_state["unrelated_ui_key"] == "keep-me"


@pytest.mark.parametrize(
    "weak_pin",
    [
        "0000",
        "1111",
        "999999",
        "0123",
        "1234",
        "123456",
        "4321",
        "654321",
        "1212",
        "121212",
        "123123",
        "1122",
        "112233",
        "2580",
        "0852",
        "2468",
    ],
)
@pytest.mark.asyncio
async def test_weak_driver_pins_rejected_on_registration_and_manager_reset(
    weak_pin: str,
    async_db_session: AsyncSession,
) -> None:
    """Task 2: Trivial/guessable PINs are rejected on format check, self-registration, and Manager reset."""
    await ensure_app_passcode_seeded("hub-weak-pin-pass", session=async_db_session)
    await async_db_session.commit()

    driver_ctx = AuthContext.driver(passcode_version=1)
    mgr_ctx = AuthContext.manager("fleet.manager@example.com")

    with pytest.raises(ValueError, match="too easy to guess"):
        validate_driver_pin_format(weak_pin)

    with pytest.raises(ValueError, match="too easy to guess"):
        await register_driver_pin(
            "Alex", weak_pin, auth_context=driver_ctx, session=async_db_session
        )

    with pytest.raises(ValueError, match="too easy to guess"):
        await manager_reset_driver_pin(
            "Alex", new_pin=weak_pin, auth_context=mgr_ctx, session=async_db_session
        )


@pytest.mark.asyncio
async def test_strong_driver_pins_accepted_and_legacy_weak_pin_still_verifies(
    async_db_session: AsyncSession,
    fake_session_state: AttrDict,
) -> None:
    """
    Task 2: Strong 4–6 digit PINs register cleanly, while an already-stored legacy weak PIN
    hash (`1234`) continues verifying normally through `verify_driver_pin` and `authenticate_driver_pin`.
    """
    await ensure_app_passcode_seeded("hub-legacy-pin-pass", session=async_db_session)
    for strong_pin in ("4829", "73915", "604829"):
        assert validate_driver_pin_format(strong_pin) == strong_pin

    # Seed active roster row and a pre-existing legacy hash for "1234" directly in `driver_pins`
    legacy_hash, legacy_salt = hash_secret("1234")
    async_db_session.add_all(
        [
            DriverProfileORM(
                name="LegacyDriver", shift_type="Morning", status="Active"
            ),
            DriverPinORM(
                driver_name="LegacyDriver",
                pin_hash=legacy_hash,
                pin_salt=legacy_salt,
                pin_version=1,
            ),
        ]
    )
    await async_db_session.commit()

    ok_verify, ver = await verify_driver_pin(
        "LegacyDriver", "1234", session=async_db_session
    )
    assert ok_verify is True
    assert ver == 1

    fake_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    fake_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    ok_auth, err = await authenticate_driver_pin(
        "LegacyDriver",
        "1234",
        session=async_db_session,
        session_state=fake_session_state,
    )
    assert ok_auth is True
    assert err == ""
    assert fake_session_state[SESSION_DRIVER_NAME_KEY] == "LegacyDriver"
    assert fake_session_state[SESSION_DRIVER_PIN_VERSION_KEY] == 1


@pytest.mark.asyncio
async def test_driver_pin_active_roster_guard_blocks_removed_and_inactive_drivers(
    async_db_session: AsyncSession,
    fake_session_state: AttrDict,
) -> None:
    """
    Task 20 (B1): Active roster drivers may register, verify, and keep PIN sessions;
    non-roster (removed) and Inactive drivers are denied with `AuthorizationError` across
    `set_driver_pin_if_unset`, `register_driver_pin`, `verify_driver_pin`,
    `authenticate_driver_pin`, and `verify_session_driver_pin_current`, while
    `get_driver_pin_status` remains read-only.
    """
    await ensure_app_passcode_seeded("hub-roster-pin-gate", session=async_db_session)
    async_db_session.add_all(
        [
            DriverProfileORM(
                name="ActiveDriver", shift_type="Morning", status="Active"
            ),
            DriverProfileORM(
                name="InactiveDriver", shift_type="Afternoon", status="Inactive"
            ),
        ]
    )
    # Pre-seed a PIN row for InactiveDriver to verify verification & session checks also fail closed
    inactive_hash, inactive_salt = hash_secret("5924")
    async_db_session.add(
        DriverPinORM(
            driver_name="InactiveDriver",
            pin_hash=inactive_hash,
            pin_salt=inactive_salt,
            pin_version=1,
        )
    )
    await async_db_session.commit()

    driver_ctx = AuthContext.driver(passcode_version=1)

    # 1. Allowed: Active roster driver registers, verifies, and passes session re-check
    reg = await register_driver_pin(
        "ActiveDriver", "4829", auth_context=driver_ctx, session=async_db_session
    )
    assert reg.has_pin is True and reg.pin_version == 1
    assert await verify_driver_pin(
        "ActiveDriver", "4829", session=async_db_session
    ) == (True, 1)

    active_pin_ctx = AuthContext.driver(
        passcode_version=1,
        driver_name="ActiveDriver",
        driver_pin_verified=True,
        driver_pin_version=1,
    )
    checked = await verify_session_driver_pin_current(
        active_pin_ctx, session=async_db_session
    )
    assert checked.driver_pin_verified is True

    # 2. Denied: Unknown / removed driver cannot register or verify a PIN
    with pytest.raises(AuthorizationError, match="active roster"):
        await set_driver_pin_if_unset("RemovedDriver", "7391", session=async_db_session)
    with pytest.raises(AuthorizationError, match="active roster"):
        await register_driver_pin(
            "RemovedDriver", "7391", auth_context=driver_ctx, session=async_db_session
        )
    with pytest.raises(AuthorizationError, match="active roster"):
        await verify_driver_pin("RemovedDriver", "7391", session=async_db_session)
    with pytest.raises(AuthorizationError, match="active roster"):
        await authenticate_driver_pin(
            "RemovedDriver", "7391", auth_context=driver_ctx, session=async_db_session
        )
    assert await async_db_session.get(DriverPinORM, "RemovedDriver") is None

    # 3. Denied: Inactive driver cannot register, verify, authenticate, or keep a PIN session
    with pytest.raises(AuthorizationError, match="active roster"):
        await set_driver_pin_if_unset(
            "InactiveDriver", "6174", session=async_db_session
        )
    with pytest.raises(AuthorizationError, match="active roster"):
        await verify_driver_pin("InactiveDriver", "5924", session=async_db_session)
    with pytest.raises(AuthorizationError, match="active roster"):
        await authenticate_driver_pin(
            "InactiveDriver", "5924", auth_context=driver_ctx, session=async_db_session
        )

    fake_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
    fake_session_state[SESSION_PASSCODE_VERSION_KEY] = 1
    fake_session_state[SESSION_DRIVER_NAME_KEY] = "InactiveDriver"
    fake_session_state[SESSION_DRIVER_PIN_VERSION_KEY] = 1
    with pytest.raises(AuthorizationError, match="active roster"):
        await verify_session_driver_pin_current(
            session=async_db_session, session_state=fake_session_state
        )
    assert SESSION_DRIVER_NAME_KEY not in fake_session_state
    assert SESSION_DRIVER_PIN_VERSION_KEY not in fake_session_state

    # 4. Read-only `get_driver_pin_status` still reports stored metadata without losing rows
    status = await get_driver_pin_status("InactiveDriver", session=async_db_session)
    assert status.has_pin is True and status.pin_version == 1


def test_logout_manager_purges_draft_schedule_saved_at(
    fake_session_state: AttrDict,
) -> None:
    """Task 14: `logout_manager()` purges `_draft_schedule_saved_at` alongside manager datasets."""
    fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "ops.lead@example.com"
    fake_session_state["draft_payload"] = {"block_label": "Private Draft"}
    fake_session_state["_draft_schedule_saved_at"] = "2026-07-05T14:30:00+00:00"
    fake_session_state["_published_schedule_sync_token"] = "2026-07-05T12:00:00+00:00|"

    logout_manager(session_state=fake_session_state)

    assert fake_session_state[SESSION_MANAGER_EMAIL_KEY] is None
    assert fake_session_state["draft_payload"] is None
    assert "_draft_schedule_saved_at" not in fake_session_state
    assert "_published_schedule_sync_token" not in fake_session_state


def test_logout_and_clear_manager_state_purge_ranking_and_quick_log_keys(
    fake_session_state: AttrDict,
) -> None:
    """Task 4 (D-003): Both `logout_manager` and `_clear_manager_only_session_state` purge all manager ranking & quick-log keys."""
    from src.auth import (
        MANAGER_RANKING_SESSION_KEY_PREFIXES,
        MANAGER_RANKING_SESSION_KEYS,
    )
    from src.schedule_manager import _clear_manager_only_session_state

    assert len(MANAGER_RANKING_SESSION_KEYS) >= 10
    assert len(MANAGER_RANKING_SESSION_KEY_PREFIXES) >= 4

    dynamic_keys = (
        "ranking_metric_weight_safety",
        "_ranking_cache_token",
        "_iboard_pending_attendance_slot",
        "_iboard_attendance_notes_101",
        "quick_log_selected_date",
        "_quick_log_modal_open",
        "daily_quick_log_filter",
    )

    # 1. `logout_manager` purges every canonical and dynamic ranking/quick-log key
    fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "ops.lead@example.com"
    fake_session_state["fleet"] = ["101"]
    for key in MANAGER_RANKING_SESSION_KEYS:
        fake_session_state[key] = {"sensitive": key}
    for key in dynamic_keys:
        fake_session_state[key] = f"secret-{key}"

    logout_manager(session_state=fake_session_state)

    assert fake_session_state[SESSION_MANAGER_EMAIL_KEY] is None
    for key in (*MANAGER_RANKING_SESSION_KEYS, *dynamic_keys):
        assert key not in fake_session_state, (
            f"{key} was not purged by logout_manager()"
        )
    assert fake_session_state["fleet"] == ["101"]

    # 2. `_clear_manager_only_session_state` purges the exact same set of keys
    clear_state = AttrDict({"fleet": ["102"]})
    for key in MANAGER_RANKING_SESSION_KEYS:
        clear_state[key] = {"sensitive": key}
    for key in dynamic_keys:
        clear_state[key] = f"secret-{key}"

    with patch.object(st, "session_state", clear_state):
        _clear_manager_only_session_state()

    for key in (*MANAGER_RANKING_SESSION_KEYS, *dynamic_keys):
        assert key not in clear_state, (
            f"{key} was not purged by _clear_manager_only_session_state()"
        )
    assert clear_state["fleet"] == ["102"]


def test_logout_and_clear_manager_state_purge_daily_quick_log_and_excused_keys(
    fake_session_state: AttrDict,
) -> None:
    """Both `logout_manager` and `_clear_manager_only_session_state` scrub Daily Quick-Log, excused-classification, and rank-toggle widget keys."""
    from src.schedule_manager import _clear_manager_only_session_state

    manager_widget_keys = (
        "qlog_class_2026-10-25_101_Morning_Alex",
        "qlog_vacate_2026-10-25_101_Morning_Alex",
        "btn_qlog_callout_2026-10-25_101_Morning_Alex",
        "btn_qlog_tardy_2026-10-25_101_Morning_Alex",
        "stats_daily_quick_log_date",
        "stats_log_callout_category",
        "stats_log_tardy_category",
        "stats_log_driver_select",
        "stats_log_notes_input",
        "stats_sched_date_sel_Alex",
        "stats_cal_date_picker_Alex",
        "stats_van_override_Alex_2026-10-25",
        "callout_stats_reclassify_select",
        "callout_stats_reclassify_cat",
        "callout_stats_window_days",
        "callout_stats_include_future",
        "callout_stats_sort_mode",
        "btn_reclassify_excused_toggle",
        "sidebar_use_rank_priority_mode",
        "draft_use_rank_priority_chk",
        "_iboard_attendance_error::primary_master",
        "_iboard_attendance_primary_master_class",
        "_iboard_attendance_primary_master_notes",
    )

    # 1. `logout_manager()` scrubs all manager quick-log / excused / rank-toggle keys
    fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "ops.lead@example.com"
    fake_session_state["fleet"] = ["101"]
    for key in manager_widget_keys:
        fake_session_state[key] = f"sensitive-{key}"

    logout_manager(session_state=fake_session_state)

    assert fake_session_state[SESSION_MANAGER_EMAIL_KEY] is None
    for key in manager_widget_keys:
        assert key not in fake_session_state, (
            f"{key} was not purged by logout_manager()"
        )
    assert fake_session_state["fleet"] == ["101"]

    # 2. `_clear_manager_only_session_state()` scrubs the exact same keys
    clear_state = AttrDict({"fleet": ["102"]})
    for key in manager_widget_keys:
        clear_state[key] = f"sensitive-{key}"

    with patch.object(st, "session_state", clear_state):
        _clear_manager_only_session_state()

    for key in manager_widget_keys:
        assert key not in clear_state, (
            f"{key} was not purged by _clear_manager_only_session_state()"
        )
    assert clear_state["fleet"] == ["102"]


def test_logout_and_clear_manager_state_purge_residual_flash_smtp_and_editor_keys(
    fake_session_state: AttrDict,
) -> None:
    """D-003: Both `logout_manager` and `_clear_manager_only_session_state` scrub residual manager flash notices, live-edit keys, editors, and SMTP fields without clearing Driver keys."""
    from src.schedule_manager import _clear_manager_only_session_state

    residual_manager_keys = {
        "_iboard_flash_notice::mgr_master": "Logged **Excused — Sick / Medical** for **Alex**",
        "_iboard_flash_notice::draft_board": "Draft saved",
        "_iboard_pending_live_edit": {"edits": []},
        "_iboard_live_edit_conflict::mgr_master_dlg_0": "conflict",
        "_iboard_last_event_id::mgr_master_iboard_0": "evt-1",
        "mgr_callout_notes_input": "Private medical note",
        "mgr_login_email_input": "fleet.manager@example.com",
        "cp_drivers_editor": {"edited_rows": {}},
        "rules_matrix_editor": {"edited_rows": {}},
        "draft_drivers_editor": {"edited_rows": {}},
        "draft_pto_staged_map": {"Alex": [1]},
        "btn_stats_submit_incident": True,
        "btn_revert_callout_record": True,
        "add_drv_email_cp": "driver@example.com",
        "drv_email_dir_editor_cp": {"Alex": "alex@example.com"},
        "email_blast_subject": "Internal blast",
        "ui_smtp_host": "smtp.internal.example",
        "ui_smtp_user": "dispatch@internal.example",
        "ui_smtp_pw": "secret-smtp-password",
        "ui_smtp_from": "dispatch@internal.example",
        "smtp_password": "secret-smtp-password",
        "swap_requests": [{"id": "s1", "notes": "private"}],
    }
    driver_safe_keys = {
        "fleet": ["101"],
        "driver_master_master_hl_driver": "ALL",
        "_iboard_flash_notice::driver_master": "Pickup submitted",
    }

    # 1. logout_manager
    fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "ops.lead@example.com"
    fake_session_state.update(residual_manager_keys)
    fake_session_state.update(driver_safe_keys)

    logout_manager(session_state=fake_session_state)

    assert fake_session_state[SESSION_MANAGER_EMAIL_KEY] is None
    assert fake_session_state["draft_payload"] is None
    for key in residual_manager_keys:
        assert key not in fake_session_state, f"{key} survived logout_manager()"
    for key, val in driver_safe_keys.items():
        assert fake_session_state[key] == val

    # 2. _clear_manager_only_session_state
    clear_state = AttrDict({**residual_manager_keys, **driver_safe_keys})
    with patch.object(st, "session_state", clear_state):
        _clear_manager_only_session_state()

    assert clear_state["draft_payload"] is None
    for key in residual_manager_keys:
        assert key not in clear_state, (
            f"{key} survived _clear_manager_only_session_state()"
        )
    for key, val in driver_safe_keys.items():
        assert clear_state[key] == val


def test_require_explicit_manager_fails_closed_even_with_ambient_manager_session(
    fake_session_state: AttrDict,
) -> None:
    """Task 4 (D-014b): `require_explicit_manager` rejects None/unauth/driver/revoked even with ambient manager session."""
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(
            os.environ,
            {
                "DESIGNATED_MANAGER_EMAILS": "ops.lead@example.com",
                "MANAGER_PIN": "424242",
                "DEV_DEMO_AUTH": "false",
            },
            clear=False,
        ),
    ):
        # Ambient session has an active Dispatch Manager!
        fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "ops.lead@example.com"
        fake_session_state[SESSION_PASSCODE_VERIFIED_KEY] = True
        fake_session_state[SESSION_PASSCODE_VERSION_KEY] = 3
        assert get_current_auth_context().is_manager is True

        # 1. Explicit None MUST fail closed despite ambient manager session
        with pytest.raises(AuthorizationError):
            require_explicit_manager(None)

        # 2. Unauthenticated fails
        with pytest.raises(AuthorizationError):
            require_explicit_manager(AuthContext.unauthenticated())

        # 3. Driver without PIN fails
        with pytest.raises(AuthorizationError):
            require_explicit_manager(AuthContext.driver(passcode_version=3))

        # 4. Driver with verified personal PIN fails
        with pytest.raises(AuthorizationError):
            require_explicit_manager(
                AuthContext.driver(
                    passcode_version=3,
                    driver_name="Alex",
                    driver_pin_verified=True,
                    driver_pin_version=1,
                )
            )

        # 5. Revoked / expired manager contexts fail
        with pytest.raises(AuthorizationError):
            require_explicit_manager(AuthContext(role="manager", manager_email=None))
        with pytest.raises(AuthorizationError):
            require_explicit_manager(
                AuthContext.manager("ops.lead@example.com", passcode_version=2),
                current_passcode_version=3,
            )
        with pytest.raises(AuthorizationError):
            require_explicit_manager(
                AuthContext.manager("former.mgr@example.com", passcode_version=3),
                verify_allowlist=True,
            )

        # 6. Valid Dispatch Manager passes
        valid_mgr = AuthContext.manager("ops.lead@example.com", passcode_version=3)
        returned = require_explicit_manager(
            valid_mgr,
            current_passcode_version=3,
            verify_allowlist=True,
        )
        assert returned == valid_mgr


def test_logout_and_demotion_purge_all_performance_and_scorecard_session_keys(
    fake_session_state: AttrDict,
) -> None:
    """Task 4 (D-014b): Both `logout_manager` and `_clear_manager_only_session_state` scrub all performance/Samsara/scorecard/coaching/exception keys."""
    from src.schedule_manager import _clear_manager_only_session_state

    private_performance_keys: dict[str, Any] = {
        "perf_overview_date_preset": "14d",
        "_perf_nav_target_driver": "Alex",
        "performance_nav_target_view": "Driver Scorecards",
        "samsara_uploaded_csv_bytes": b"Driver name,Total shifts worked\nAlex,5\n",
        "samsara_preview_payload": {"fingerprint": "fp-1", "issues": []},
        "scorecard_print_download_bytes": b"<html><body>Private 1-on-1</body></html>",
        "scorecard_selected_driver": "Alex",
        "coaching_manager_notes_input": "CONFIDENTIAL_COACHING_NOTE",
        "perf_exc_selected_category": "vehicle_failure",
        "ranking_snapshots_cache": {"Alex": "snapshot"},
        "mgr_callout_notes_input": "legacy manager note",
    }
    driver_safe_keys: dict[str, Any] = {
        "fleet": ["101"],
        "driver_master_master_hl_driver": "ALL",
        SESSION_PASSCODE_VERIFIED_KEY: True,
        SESSION_PASSCODE_VERSION_KEY: 1,
    }

    # Path 1: logout_manager()
    fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "ops.lead@example.com"
    fake_session_state.update(private_performance_keys)
    fake_session_state.update(driver_safe_keys)

    logout_manager(session_state=fake_session_state)

    assert fake_session_state[SESSION_MANAGER_EMAIL_KEY] is None
    for key in private_performance_keys:
        assert key not in fake_session_state, f"{key} survived logout_manager()"
    for key, val in driver_safe_keys.items():
        assert fake_session_state[key] == val

    # Path 2: demotion to Driver via _clear_manager_only_session_state()
    demote_state = AttrDict({**private_performance_keys, **driver_safe_keys})
    with patch.object(st, "session_state", demote_state):
        _clear_manager_only_session_state()

    for key in private_performance_keys:
        assert key not in demote_state, (
            f"{key} survived _clear_manager_only_session_state()"
        )
    for key, val in driver_safe_keys.items():
        assert demote_state[key] == val


@pytest.mark.asyncio
async def test_format_manager_actor_trims_falls_back_truncates_and_preserves_login(
    async_db_session: AsyncSession,
    fake_session_state: AttrDict,
) -> None:
    """R04: Canonical `format_manager_actor` trims, falls back, caps length at 128, and preserves login behavior."""
    assert DEFAULT_MANAGER_ACTOR == "manager"
    assert MAX_MANAGER_ACTOR_LEN == 128

    # Normal manager email preserved
    normal_ctx = AuthContext.manager("fleet.manager@example.com")
    assert format_manager_actor(normal_ctx) == "fleet.manager@example.com"

    # Leading/trailing whitespace trimmed without mutating case
    padded_ctx = AuthContext(
        role="manager", manager_email="  Ops.Lead@Example.com \t\n "
    )
    assert format_manager_actor(padded_ctx) == "Ops.Lead@Example.com"

    # None, empty, whitespace-only, and non-manager contexts fall back to "manager"
    for fallback_ctx in (
        AuthContext(role="manager", manager_email=None),
        AuthContext(role="manager", manager_email=""),
        AuthContext(role="manager", manager_email="   \t\n  "),
        AuthContext.unauthenticated(),
        AuthContext.driver(passcode_version=1),
    ):
        assert format_manager_actor(fallback_ctx) == "manager"

    # Exact 128-character email is preserved; longer emails truncate after trimming
    exact_128 = f"{'a' * 116}@example.com"
    assert len(exact_128) == 128
    assert format_manager_actor(AuthContext.manager(exact_128)) == exact_128

    overlong_email = f"{'m' * 140}@example.com"
    padded_overlong = f"   {'b' * 130}   "
    assert (
        format_manager_actor(AuthContext.manager(overlong_email))
        == overlong_email[:128]
    )
    assert len(format_manager_actor(AuthContext.manager(overlong_email))) == 128
    assert format_manager_actor(
        AuthContext(role="manager", manager_email=padded_overlong)
    ) == ("b" * 128)

    # Manager login behavior is unchanged and feeds directly into format_manager_actor
    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.dict(
            os.environ,
            {
                "DESIGNATED_MANAGER_EMAILS": "ops.lead@example.com",
                "MANAGER_PIN": "424242",
                "DEV_DEMO_AUTH": "false",
            },
            clear=False,
        ),
    ):
        ok_bad, err_bad = authenticate_manager(
            "ops.lead@example.com", "000000", now=100.0
        )
        assert ok_bad is False
        assert err_bad == UNIFORM_AUTH_ERROR

        ok_good, logged_in = authenticate_manager(
            "  Ops.Lead@Example.com  ", "424242", now=101.0
        )
        assert ok_good is True
        assert logged_in == "ops.lead@example.com"
        assert (
            format_manager_actor(get_current_auth_context()) == "ops.lead@example.com"
        )

    # Auth manager mutations also use canonical bounded attribution
    await ensure_app_passcode_seeded("seed-pass-r04", session=async_db_session)
    async_db_session.add(
        DriverProfileORM(name="Alex", shift_type="Morning", status="Active")
    )
    await async_db_session.flush()
    await set_driver_pin_if_unset("Alex", "4829", session=async_db_session)

    long_mgr_ctx = AuthContext.manager(overlong_email)
    rotated = await rotate_shared_app_passcode(
        "seed-pass-r04-next",
        auth_context=long_mgr_ctx,
        session=async_db_session,
    )
    assert rotated.updated_by == overlong_email[:128]
    assert len(rotated.updated_by) == 128

    reset_status = await manager_reset_driver_pin(
        "Alex",
        auth_context=AuthContext(role="manager", manager_email="   "),
        session=async_db_session,
    )
    assert reset_status.reset_by == "manager"
