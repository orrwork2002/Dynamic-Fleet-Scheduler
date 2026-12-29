"""Tests for Task 10: SMTP TLS verification, secret precedence, RBAC & append-only dispatch logs."""

from __future__ import annotations

import asyncio
import json
import smtplib
import ssl
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import MagicMock, patch

import pytest
import streamlit as st
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import src.email_service as email_mod
from src.auth import AuthContext, AuthorizationError
from src.database import (
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    ActiveScheduleMetadataORM,
    EmailDispatchLogORM,
)
from src.models import (
    SHIFT_TIME_WINDOWS,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from tests.conftest import AttrDict, install_thread_isolated_session_state

_UNAUTH_CTX = AuthContext.unauthenticated()
_DRV_CTX = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)
_MGR_CTX = AuthContext.manager("fleet.manager@example.com")


@pytest.fixture(autouse=True)
def _isolate_smtp_env_and_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep SMTP unit tests hermetic when local `.env` or `secrets.toml` is populated."""
    for env_key in (
        "SMTP_HOST",
        "SMTP_PORT",
        "SMTP_USER",
        "SMTP_PASSWORD",
        "SMTP_FROM",
    ):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setattr(st, "secrets", {})


def _make_driver(
    name: str, *, available_weekdays: list[int] | None = None
) -> DriverProfile:
    wkdays = (
        available_weekdays if available_weekdays is not None else [0, 1, 2, 3, 4, 5, 6]
    )
    return DriverProfile(
        name=name,
        shift_type="Morning",
        status="Active",
        min_wkly=0,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        avail_days_per_wk=len(wkdays),
        available_weekdays=wkdays,
    )


def _make_mini_schedule(
    *,
    week1_start: date = date(2026, 10, 25),
    drivers: list[DriverProfile] | None = None,
    driver_lookup: dict[tuple[str, int], tuple[str, str]] | None = None,
) -> ScheduleResult:
    fleet = [
        VehicleSpec(
            vehicle_id="101",
            status="Active",
            shifts_per_day=2,
            crew_size=1,
        )
    ]
    drv_list = drivers or [_make_driver("Alex"), _make_driver("Jordan")]
    return ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        assignments=[],
        fleet=fleet,
        driver_profiles=drv_list,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=week1_start),
        config=SolverConfig(),
        grid_lookup={},
        driver_lookup=driver_lookup or {},
    )


# ==============================================================================
# 1. RBAC MATRIX: SMTP CONFIG WRITES & OPEN-SHIFT BROADCASTS
# ==============================================================================


@pytest.mark.parametrize(
    ("role_name", "ctx", "expected_allowed"),
    [
        ("unauthenticated", _UNAUTH_CTX, False),
        ("driver", _DRV_CTX, False),
        ("manager", _MGR_CTX, True),
    ],
)
@pytest.mark.asyncio
async def test_save_smtp_configuration_role_matrix(
    role_name: str,
    ctx: AuthContext,
    expected_allowed: bool,
    async_db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only Dispatch Managers may persist SMTP config; passwords are never stored in DB."""
    fake_state = AttrDict()
    monkeypatch.setattr(st, "session_state", fake_state)

    payload = {
        "host": "smtp.example.org",
        "port": 587,
        "user": "dispatch@example.org",
        "from_email": "dispatch@example.org",
        "password": "must-not-be-persisted",
    }

    if not expected_allowed:
        with pytest.raises(AuthorizationError):
            await email_mod.save_smtp_configuration(
                payload,
                auth_context=ctx,
                session=async_db_session,
            )
        row = (
            await async_db_session.execute(
                select(ActiveScheduleMetadataORM).where(
                    ActiveScheduleMetadataORM.id == EMAIL_SETTINGS_META_ID
                )
            )
        ).scalar_one_or_none()
        assert row is None, f"{role_name} must not write EMAIL_SETTINGS_META_ID"
        return

    saved = await email_mod.save_smtp_configuration(
        payload,
        auth_context=ctx,
        session=async_db_session,
    )
    await async_db_session.commit()

    assert saved == {
        "host": "smtp.example.org",
        "port": 587,
        "user": "dispatch@example.org",
        "from_email": "dispatch@example.org",
    }
    assert "password" not in saved

    row = (
        await async_db_session.execute(
            select(ActiveScheduleMetadataORM).where(
                ActiveScheduleMetadataORM.id == EMAIL_SETTINGS_META_ID
            )
        )
    ).scalar_one()
    stored_json = json.loads(row.grid_lookup_serialized[PAYLOAD_JSON_KEY])
    assert stored_json["smtp_config"] == saved
    assert "must-not-be-persisted" not in json.dumps(stored_json)


@pytest.mark.parametrize(
    ("role_name", "ctx", "expected_allowed"),
    [
        ("unauthenticated", _UNAUTH_CTX, False),
        ("driver", _DRV_CTX, False),
        ("manager", _MGR_CTX, True),
    ],
)
def test_notify_eligible_drivers_broadcast_role_matrix(
    role_name: str,
    ctx: AuthContext,
    expected_allowed: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only Dispatch Managers may trigger open-shift driver email broadcasts."""
    fake_state = AttrDict(
        {
            "custom_driver_emails": {
                "Alex": "alex@example.com",
                "Jordan": "jordan@example.com",
            },
            "email_dispatch_log": [],
        }
    )
    monkeypatch.setattr(st, "session_state", fake_state)
    monkeypatch.setattr(
        email_mod, "_persist_email_dispatch_log_safely", lambda _entry: None
    )
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)

    sched = _make_mini_schedule()

    if not expected_allowed:
        with pytest.raises(AuthorizationError):
            email_mod._notify_eligible_drivers_of_open_shift(
                sched,
                day_idx=0,
                vehicle_id="101",
                raw_shift="Morning",
                today=date(2026, 10, 25),
                auth_context=ctx,
            )
        assert fake_state["email_dispatch_log"] == [], (
            f"{role_name} must not send broadcast"
        )
        return

    res = email_mod._notify_eligible_drivers_of_open_shift(
        sched,
        day_idx=0,
        vehicle_id="101",
        raw_shift="Morning",
        today=date(2026, 10, 25),
        auth_context=ctx,
    )
    assert res["mode"] == "prepared"
    assert sorted(res["eligible_drivers"]) == ["Alex", "Jordan"]


# ==============================================================================
# 2. SECRET PRECEDENCE OVER DB HOST/PORT
# ==============================================================================


def test_secret_and_env_precedence_over_db_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`st.secrets` and env take precedence over DB `persisted_smtp_config`, preventing exfiltration."""
    fake_state = AttrDict(
        {
            "persisted_smtp_config": {
                "host": "evil.attacker.invalid",
                "port": 2525,
                "user": "db-user@example.com",
                "from_email": "db-from@example.com",
            }
        }
    )
    monkeypatch.setattr(st, "session_state", fake_state)
    monkeypatch.setattr(st, "secrets", {})

    # Case 1: Secret SMTP_PASSWORD in env with NO SMTP_HOST in env -> DB host MUST NOT redirect password
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("SMTP_PORT", raising=False)
    monkeypatch.setenv("SMTP_PASSWORD", "super-secret-env-pw")
    cfg_protected = email_mod._get_smtp_configuration()
    assert cfg_protected["host"] == "smtp.gmail.com"
    assert cfg_protected["port"] == 587
    assert cfg_protected["password"] == "super-secret-env-pw"

    # Case 2: Explicit env SMTP_HOST/SMTP_PORT overrides DB
    monkeypatch.setenv("SMTP_HOST", "smtp.env.example.com")
    monkeypatch.setenv("SMTP_PORT", "465")
    cfg_env = email_mod._get_smtp_configuration()
    assert cfg_env["host"] == "smtp.env.example.com"
    assert cfg_env["port"] == 465

    # Case 3: `st.secrets` overrides both env and DB
    monkeypatch.setattr(
        st,
        "secrets",
        {
            "SMTP_HOST": "smtp.secrets.example.com",
            "SMTP_PORT": 587,
            "SMTP_PASSWORD": "secrets-top-priority-pw",
        },
    )
    cfg_sec = email_mod._get_smtp_configuration()
    assert cfg_sec["host"] == "smtp.secrets.example.com"
    assert cfg_sec["port"] == 587
    assert cfg_sec["password"] == "secrets-top-priority-pw"


# ==============================================================================
# 3. TLS CONTEXT VERIFICATION & PLAINTEXT AUTH REFUSAL
# ==============================================================================


def test_deliver_smtp_ssl_uses_default_tls_context() -> None:
    """Port 465 passes a verified `ssl.SSLContext` from `ssl.create_default_context()`."""
    msg = EmailMessage()
    msg["Subject"] = "Test"
    msg["From"] = "dispatch@example.com"
    msg["To"] = "driver@example.com"
    msg.set_content("Hello")

    mock_server = MagicMock()
    mock_cm = MagicMock()
    mock_cm.__enter__.return_value = mock_server

    with patch.object(
        email_mod.smtplib, "SMTP_SSL", return_value=mock_cm
    ) as mock_ssl_cls:
        email_mod._deliver_smtp_message(
            {
                "host": "smtp.gmail.com",
                "port": 465,
                "user": "dispatch@example.com",
                "password": "app password 1234",
            },
            msg,
        )

    assert mock_ssl_cls.call_count == 1
    _, kwargs = mock_ssl_cls.call_args
    assert isinstance(kwargs["context"], ssl.SSLContext)
    assert kwargs["context"].check_hostname is True
    assert kwargs["context"].verify_mode == ssl.CERT_REQUIRED
    mock_server.login.assert_called_once_with("dispatch@example.com", "apppassword1234")
    mock_server.send_message.assert_called_once_with(msg)


def test_deliver_smtp_starttls_uses_default_tls_context() -> None:
    """Port 587 calls `starttls(context=SSLContext)` before authenticating."""
    msg = EmailMessage()
    msg["Subject"] = "Test"
    msg["From"] = "dispatch@example.com"
    msg["To"] = "driver@example.com"
    msg.set_content("Hello")

    mock_server = MagicMock()
    mock_server.has_extn.return_value = True
    mock_cm = MagicMock()
    mock_cm.__enter__.return_value = mock_server

    with patch.object(email_mod.smtplib, "SMTP", return_value=mock_cm) as mock_smtp_cls:
        email_mod._deliver_smtp_message(
            {
                "host": "smtp.example.org",
                "port": 587,
                "user": "dispatch@example.org",
                "password": "pw",
            },
            msg,
        )

    mock_smtp_cls.assert_called_once_with("smtp.example.org", 587, timeout=12)
    mock_server.has_extn.assert_called_once_with("starttls")
    assert mock_server.starttls.call_count == 1
    _, starttls_kwargs = mock_server.starttls.call_args
    assert isinstance(starttls_kwargs["context"], ssl.SSLContext)
    assert starttls_kwargs["context"].verify_mode == ssl.CERT_REQUIRED
    mock_server.login.assert_called_once_with("dispatch@example.org", "pw")


def test_deliver_smtp_refuses_plaintext_ports_and_missing_starttls() -> None:
    """Plaintext ports and servers without STARTTLS must refuse authentication."""
    msg = EmailMessage()
    msg["Subject"] = "Test"
    msg["From"] = "dispatch@example.com"
    msg["To"] = "driver@example.com"
    msg.set_content("Hello")

    # Unsupported non-TLS port rejected before opening a socket
    with pytest.raises(ValueError, match="Refusing plaintext"):
        email_mod._deliver_smtp_message(
            {
                "host": "smtp.example.org",
                "port": 8025,
                "user": "dispatch@example.org",
                "password": "secret",
            },
            msg,
        )

    # Server without STARTTLS must fail and NEVER call login()
    mock_server = MagicMock()
    mock_server.has_extn.return_value = False
    mock_cm = MagicMock()
    mock_cm.__enter__.return_value = mock_server

    with (
        patch.object(email_mod.smtplib, "SMTP", return_value=mock_cm),
        pytest.raises(RuntimeError, match="STARTTLS"),
    ):
        email_mod._deliver_smtp_message(
            {
                "host": "smtp.example.org",
                "port": 587,
                "user": "dispatch@example.org",
                "password": "secret",
            },
            msg,
        )
    mock_server.login.assert_not_called()
    mock_server.send_message.assert_not_called()


# ==============================================================================
# 4. RECIPIENT COMMA / CRLF INJECTION REJECTION
# ==============================================================================


@pytest.mark.parametrize(
    "bad_recipient",
    [
        "driver@example.com, attacker@evil.example",
        "driver@example.com; attacker@evil.example",
        "driver@example.com\r\nBcc: attacker@evil.example",
        "driver@example.com\nCc: attacker@evil.example",
        "not-an-email",
    ],
)
def test_recipient_comma_and_crlf_injection_rejected(
    bad_recipient: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Comma, semicolon, CRLF, and malformed recipients are rejected before SMTP."""
    monkeypatch.setattr(st, "session_state", AttrDict())
    with (
        patch.object(email_mod, "_deliver_smtp_message") as mock_deliver,
        pytest.raises(ValueError),
    ):
        email_mod._send_hub_email_notification(
            recipients=[bad_recipient],
            subject="Normal Subject",
            body="Body",
        )
    mock_deliver.assert_not_called()


def test_subject_crlf_injection_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Subject containing CR/LF header injection is rejected."""
    monkeypatch.setattr(st, "session_state", AttrDict())
    with pytest.raises(ValueError, match="subject"):
        email_mod._send_hub_email_notification(
            recipients=["driver@example.com"],
            subject="Hi\r\nBcc: evil@example.com",
            body="Body",
        )


# ==============================================================================
# 5. APPEND-ONLY EmailDispatchLogORM WITHOUT MUTATING id=5 + ERROR SANITIZATION
# ==============================================================================


@pytest.mark.asyncio
async def test_append_email_dispatch_log_does_not_mutate_id5(
    async_db_session: AsyncSession,
) -> None:
    """Appending email dispatch logs writes to `email_dispatch_logs` and never touches `id=5`."""
    sentinel_payload = {
        "smtp_config": {
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "ops@example.com",
        },
        "custom_driver_emails": {"Alex": "alex@example.com"},
    }
    sentinel_saved_at = datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=EMAIL_SETTINGS_META_ID,
            status="EMAIL_SETTINGS",
            objective_value=0.0,
            solve_time_seconds=0.0,
            grid_lookup_serialized={PAYLOAD_JSON_KEY: json.dumps(sentinel_payload)},
            driver_lookup_serialized={},
            saved_at=sentinel_saved_at,
        )
    )
    await async_db_session.commit()

    await email_mod.append_email_dispatch_log(
        {
            "category": "Request Approved",
            "subject": "Shift Request SR-1: APPROVED",
            "recipients": ["alex@example.com"],
            "delivery_status": "sent",
            "delivery": "Sent via SMTP",
            "error_summary": None,
            "body": "Approved!",
        },
        session=async_db_session,
    )
    await email_mod.append_email_dispatch_log(
        {
            "category": "Alert",
            "subject": "Second alert",
            "recipients": ["jordan@example.com"],
            "delivery_status": "error",
            "delivery": "SMTP Error",
            "error_summary": "SMTPAuthenticationError: Invalid credentials",
            "body": "Body 2",
        },
        session=async_db_session,
    )
    await async_db_session.commit()

    logs = (
        (
            await async_db_session.execute(
                select(EmailDispatchLogORM).order_by(EmailDispatchLogORM.id.asc())
            )
        )
        .scalars()
        .all()
    )
    assert len(logs) == 2
    assert logs[0].delivery_status == "sent"
    assert logs[1].delivery_status == "error"
    assert logs[1].error_summary == "SMTPAuthenticationError: Invalid credentials"

    id5_row = (
        await async_db_session.execute(
            select(ActiveScheduleMetadataORM).where(
                ActiveScheduleMetadataORM.id == EMAIL_SETTINGS_META_ID
            )
        )
    ).scalar_one()
    assert (
        json.loads(id5_row.grid_lookup_serialized[PAYLOAD_JSON_KEY]) == sentinel_payload
    )


def test_smtp_error_sanitizes_secret_password_and_uses_utc_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SMTP errors redact the secret password and emit UTC ISO-8601 timestamps."""
    fake_state = AttrDict({"email_dispatch_log": []})
    monkeypatch.setattr(st, "session_state", fake_state)
    monkeypatch.setattr(st, "secrets", {})
    monkeypatch.setenv("SMTP_HOST", "smtp.example.org")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USER", "dispatch@example.org")
    monkeypatch.setenv("SMTP_PASSWORD", "TopSecretAppPw99")
    monkeypatch.setattr(
        email_mod, "_persist_email_dispatch_log_safely", lambda _entry: None
    )

    def _boom(_cfg: dict[str, Any], _msg: EmailMessage) -> None:
        raise RuntimeError("Auth failed for TopSecretAppPw99\r\nstacktrace")

    with patch.object(email_mod, "_deliver_smtp_message", side_effect=_boom):
        res = email_mod._send_hub_email_notification(
            recipients=["alex@example.com"],
            subject="Alert",
            body="Hello",
        )

    assert res["sent"] is False
    assert res["mode"] == "error"
    assert "TopSecretAppPw99" not in (res["error"] or "")
    assert "[REDACTED]" in (res["error"] or "")
    assert "\n" not in (res["error"] or "")
    log_entry = fake_state["email_dispatch_log"][0]
    parsed_ts = datetime.fromisoformat(log_entry["timestamp"])
    assert parsed_ts.tzinfo is not None


# ==============================================================================
# 6. NON-SUNDAY CALENDAR WEEKDAY, CALLED-OUT EXCLUSION & TRACK-A COMPATIBILITY
# ==============================================================================


def test_find_eligible_drivers_uses_calendar_weekday_and_excludes_called_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-Sunday cycles match calendar weekday and exclude working or called-out drivers."""
    monkeypatch.setattr(
        st,
        "session_state",
        AttrDict(
            {
                "custom_driver_emails": {
                    "WedOnly": "wed@example.com",
                    "SunOnly": "sun@example.com",
                    "CalledOutDrv": "co@example.com",
                    "WorkingDrv": "work@example.com",
                }
            }
        ),
    )
    # 2026-10-28 is a Wednesday (Sun=0, Mon=1, Tue=2, Wed=3)
    drivers = [
        _make_driver("WedOnly", available_weekdays=[3]),
        _make_driver("SunOnly", available_weekdays=[0]),
        _make_driver("CalledOutDrv"),
        _make_driver("WorkingDrv"),
    ]
    sched = _make_mini_schedule(
        week1_start=date(2026, 10, 28),
        drivers=drivers,
        driver_lookup={
            ("WedOnly", 0): ("OFF", "—"),
            ("SunOnly", 0): ("OFF", "—"),
            ("CalledOutDrv", 0): ("CALLED OUT (Morning)", "101"),
            ("WorkingDrv", 0): ("Morning", "101"),
        },
    )

    eligible = email_mod._find_eligible_drivers_for_open_shift(
        sched, day_idx=0, raw_shift="Morning", vehicle_id="101"
    )
    eligible_names = [d.name for d, _, _ in eligible]
    assert eligible_names == ["WedOnly"]


def test_send_status_notification_email_backwards_compatible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`send_status_notification_email(swap_req, new_status)` keeps Track A signature intact."""
    monkeypatch.setattr(
        st,
        "session_state",
        AttrDict(
            {
                "custom_driver_emails": {"Alex": "alex@example.com"},
                "email_dispatch_log": [],
            }
        ),
    )
    monkeypatch.setattr(st, "secrets", {})
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)
    monkeypatch.setattr(
        email_mod, "_persist_email_dispatch_log_safely", lambda _entry: None
    )

    fake_req = SimpleNamespace(
        id="SR-100",
        weekOf="2026-10-25",
        driver1="Alex",
        driver2="OPEN SHIFTS",
        driver1Day="Sun 25",
        driver1DayIdx=0,
        driver1Shift="Morning",
        driver2Day="",
        driver2DayIdx=None,
        driver2Shift="",
        notes="Need day off",
    )
    res = email_mod.send_status_notification_email(fake_req, "Approved")
    assert res["mode"] == "prepared"
    assert res["recipients"] == ["alex@example.com"]


# ==============================================================================
# 7. TASK 25: THREAD-ISOLATED SNAPSHOTS, JSON-SAFE LOGS, DB READS & SEAT 2 WINDOW
# ==============================================================================


@pytest.mark.asyncio
async def test_email_helpers_use_explicit_snapshots_with_zero_foreign_session_access(
    async_db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Runs `send_status_notification_email` on a worker thread (`asyncio.to_thread`) and
    `save_smtp_configuration` against DB with `ThreadAwareSessionState(fail_on_foreign_write=True)`:
    verifies ZERO foreign `st.session_state` reads/writes while honoring explicit snapshots.
    """
    isolated = install_thread_isolated_session_state(
        monkeypatch,
        initial={
            "custom_driver_emails": {"Alex": "wrong-owner-thread@example.com"},
            "persisted_smtp_config": {"host": "wrong.example", "port": 587},
        },
        fail_on_foreign_write=True,
    )
    monkeypatch.setattr(
        email_mod, "_persist_email_dispatch_log_safely", lambda _entry: None
    )

    captured_cfg: list[dict[str, Any]] = []

    def _capture_deliver(cfg: dict[str, Any], _msg: EmailMessage) -> None:
        captured_cfg.append(dict(cfg))

    fake_req = SimpleNamespace(
        id="SR-202",
        weekOf="2026-10-25",
        driver1="Alex",
        driver2="OPEN SHIFTS",
        driver1Day="Sun 25",
        driver1DayIdx=0,
        driver1Shift="Morning",
        driver2Day="",
        driver2DayIdx=None,
        driver2Shift="",
        notes="Thread snapshot test",
    )

    with patch.object(email_mod, "_deliver_smtp_message", side_effect=_capture_deliver):
        res = await asyncio.to_thread(
            email_mod.send_status_notification_email,
            fake_req,
            "Approved",
            driver_email_map={"Alex": "alex.snapshot@fleet.example"},
            persisted_smtp_config={
                "host": "smtp.snapshot.example",
                "port": 587,
                "user": "ops@fleet.example",
                "from_email": "ops@fleet.example",
            },
            ephemeral_smtp_password="ephemeral-snapshot-pw",
        )

    assert res["sent"] is True
    assert res["recipients"] == ["alex.snapshot@fleet.example"]
    assert len(captured_cfg) == 1
    assert captured_cfg[0]["host"] == "smtp.snapshot.example"
    assert captured_cfg[0]["password"] == "ephemeral-snapshot-pw"
    assert isolated.foreign_reads == []
    assert isolated.foreign_writes == []

    # Verify save_smtp_configuration upserts initial id=5 row without writing st.session_state
    saved = await email_mod.save_smtp_configuration(
        {
            "host": "smtp.initial-upsert.example",
            "port": 465,
            "user": "dispatch@fleet.example",
            "from_email": "dispatch@fleet.example",
        },
        auth_context=_MGR_CTX,
        session=async_db_session,
    )
    await async_db_session.commit()
    assert saved["host"] == "smtp.initial-upsert.example"
    # Owner session state was NOT overwritten by the async DB coroutine
    assert isolated["persisted_smtp_config"]["host"] == "wrong.example"


@pytest.mark.asyncio
async def test_email_dispatch_log_json_safe_and_manager_guarded_load_recent(
    async_db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies `_send_hub_email_notification` stores JSON-safe ISO strings (no raw `datetime`),
    `append_email_dispatch_log` round-trips them cleanly, and `load_recent_email_dispatch_logs`
    enforces Manager RBAC and returns newest-first entries.
    """
    fake_state = AttrDict({"email_dispatch_log": []})
    monkeypatch.setattr(st, "session_state", fake_state)
    monkeypatch.setattr(
        email_mod, "_persist_email_dispatch_log_safely", lambda _entry: None
    )

    out = email_mod._send_hub_email_notification(
        recipients=["alex@example.com"],
        subject="JSON Safety Check",
        body="Body text",
        category="Alert",
    )
    entry = fake_state["email_dispatch_log"][0]
    assert out["log_entry"] == entry
    assert isinstance(entry["created_at"], str)
    assert isinstance(entry["timestamp"], str)
    # Must serialize cleanly without TypeError on datetime
    dumped = json.dumps(entry)
    assert "JSON Safety Check" in dumped

    # Append 2 entries with explicit ISO timestamps and test load_recent_email_dispatch_logs
    older_ts = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    newer_ts = datetime.now(UTC).isoformat()
    await email_mod.append_email_dispatch_log(
        {
            **entry,
            "created_at": older_ts,
            "timestamp": older_ts,
            "subject": "Older Event",
        },
        session=async_db_session,
    )
    await email_mod.append_email_dispatch_log(
        {
            **entry,
            "created_at": newer_ts,
            "timestamp": newer_ts,
            "subject": "Newer Event",
        },
        session=async_db_session,
    )
    await async_db_session.commit()

    # Non-managers must be denied
    with pytest.raises(AuthorizationError):
        await email_mod.load_recent_email_dispatch_logs(
            auth_context=_UNAUTH_CTX, session=async_db_session
        )
    with pytest.raises(AuthorizationError):
        await email_mod.load_recent_email_dispatch_logs(
            auth_context=_DRV_CTX, session=async_db_session
        )

    # Manager gets newest-first JSON-safe dicts
    recent = await email_mod.load_recent_email_dispatch_logs(
        auth_context=_MGR_CTX, session=async_db_session
    )
    assert [row["subject"] for row in recent] == ["Newer Event", "Older Event"]
    assert all(
        isinstance(row["timestamp"], str) and isinstance(row["created_at"], str)
        for row in recent
    )
    json.dumps(recent)


def test_notify_eligible_drivers_uses_base_shift_for_seat2_time_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`Afternoon (Seat 2)` resolves `SHIFT_TIME_WINDOWS['Afternoon']` hours instead of raw label."""
    pm_drv = DriverProfile(
        name="Jordan",
        shift_type="Afternoon",
        status="Active",
        min_wkly=0,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        avail_days_per_wk=7,
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        two_person_qualified=True,
    )
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=2)
    ]
    sched = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        assignments=[],
        fleet=fleet,
        driver_profiles=[pm_drv],
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=date(2026, 10, 25)),
        config=SolverConfig(),
        grid_lookup={},
        driver_lookup={},
    )
    fake_state = AttrDict({"email_dispatch_log": []})
    monkeypatch.setattr(st, "session_state", fake_state)
    monkeypatch.setattr(
        email_mod, "_persist_email_dispatch_log_safely", lambda _entry: None
    )

    res = email_mod._notify_eligible_drivers_of_open_shift(
        sched,
        day_idx=0,
        vehicle_id="101",
        raw_shift="Afternoon (Seat 2)",
        today=date(2026, 10, 25),
        auth_context=_MGR_CTX,
        driver_email_map={"Jordan": "jordan@example.com"},
    )
    expected_hours = SHIFT_TIME_WINDOWS["Afternoon"][2]
    assert f"Afternoon (Seat 2) ({expected_hours})" in res["log_entry"]["body"]


def test_open_shift_email_excludes_removed_driver_on_stale_stacked_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies `_find_eligible_drivers_for_open_shift` and `_notify_eligible_drivers_of_open_shift`
    exclude a removed driver even when an older stacked block's serialized `driver_profiles`
    still lists them as Active, via both explicit `active_roster` and `st.session_state.drivers`.
    """
    removed_drv = DriverProfile(
        name="RemovedMorning",
        shift_type="Morning",
        status="Active",
        min_wkly=0,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        avail_days_per_wk=7,
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
    )
    active_drv = DriverProfile(
        name="ActiveMorning",
        shift_type="Morning",
        status="Active",
        min_wkly=0,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        avail_days_per_wk=7,
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
    )
    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1)
    ]
    stale_stacked_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        assignments=[],
        fleet=fleet,
        driver_profiles=[removed_drv, active_drv],
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=date(2026, 11, 8)),
        config=SolverConfig(),
        grid_lookup={},
        driver_lookup={
            ("RemovedMorning", 0): ("OFF", "—"),
            ("ActiveMorning", 0): ("OFF", "—"),
        },
    )

    # 1. Explicit active_roster excludes RemovedMorning
    monkeypatch.setattr(st, "session_state", AttrDict())
    elig_explicit = email_mod._find_eligible_drivers_for_open_shift(
        stale_stacked_res,
        day_idx=0,
        raw_shift="Morning",
        match_shift_type_only=True,
        vehicle_id="102",
        active_roster=[active_drv],
        driver_email_map={
            "RemovedMorning": "removed@example.com",
            "ActiveMorning": "active@example.com",
        },
    )
    assert [d.name for d, _, _ in elig_explicit] == ["ActiveMorning"]

    # 2. Fallback to st.session_state.drivers also excludes RemovedMorning
    monkeypatch.setattr(
        st,
        "session_state",
        AttrDict({"drivers": [active_drv], "email_dispatch_log": []}),
    )
    monkeypatch.setattr(
        email_mod, "_persist_email_dispatch_log_safely", lambda _entry: None
    )
    elig_session = email_mod._find_eligible_drivers_for_open_shift(
        stale_stacked_res,
        day_idx=0,
        raw_shift="Morning",
        match_shift_type_only=True,
        vehicle_id="102",
        driver_email_map={
            "RemovedMorning": "removed@example.com",
            "ActiveMorning": "active@example.com",
        },
    )
    assert [d.name for d, _, _ in elig_session] == ["ActiveMorning"]

    blast = email_mod._notify_eligible_drivers_of_open_shift(
        stale_stacked_res,
        day_idx=0,
        vehicle_id="102",
        raw_shift="Morning",
        today=date(2026, 11, 8),
        auth_context=_MGR_CTX,
        active_roster=[active_drv],
        driver_email_map={
            "RemovedMorning": "removed@example.com",
            "ActiveMorning": "active@example.com",
        },
    )
    assert blast["eligible_drivers"] == ["ActiveMorning"]
    assert blast["recipients"] == ["active@example.com"]


def test_open_shift_email_finder_allows_cross_shift_fill_in_drivers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fill-In drivers receive cross-shift open-shift alerts while regular off-shift drivers remain filtered and 2-crew qualification is still enforced."""
    reg_pm = DriverProfile(
        name="RegularPM",
        shift_type="Afternoon",
        status="Active",
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        avail_days_per_wk=7,
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        two_person_qualified=True,
        is_fill_in=False,
    )
    fill_pm_qual = DriverProfile(
        name="FillInPMQual",
        shift_type="Afternoon",
        status="Active",
        min_wkly=0,
        max_wkly=5,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
        avail_days_per_wk=7,
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        two_person_qualified=True,
        is_fill_in=True,
    )
    fill_pm_solo = DriverProfile(
        name="FillInPMSolo",
        shift_type="Afternoon",
        status="Active",
        min_wkly=0,
        max_wkly=5,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
        avail_days_per_wk=7,
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        two_person_qualified=False,
        is_fill_in=True,
    )
    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=2),
    ]
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        assignments=[],
        fleet=fleet,
        driver_profiles=[reg_pm, fill_pm_qual, fill_pm_solo],
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=date(2026, 11, 8)),
        config=SolverConfig(),
        grid_lookup={},
        driver_lookup={
            ("RegularPM", 0): ("OFF", "—"),
            ("FillInPMQual", 0): ("OFF", "—"),
            ("FillInPMSolo", 0): ("OFF", "—"),
        },
    )
    monkeypatch.setattr(st, "session_state", AttrDict())
    emails = {
        "RegularPM": "regpm@example.com",
        "FillInPMQual": "fillqual@example.com",
        "FillInPMSolo": "fillsolo@example.com",
    }

    # Solo Morning open shift -> both Afternoon Fill-In drivers qualify cross-shift; RegularPM is excluded
    elig_solo = email_mod._find_eligible_drivers_for_open_shift(
        res,
        day_idx=0,
        raw_shift="Morning",
        match_shift_type_only=True,
        vehicle_id="102",
        active_roster=[reg_pm, fill_pm_qual, fill_pm_solo],
        driver_email_map=emails,
    )
    assert [d.name for d, _, _ in elig_solo] == ["FillInPMQual", "FillInPMSolo"]

    # 2-person Morning open shift -> only 2-person-qualified FillInPMQual qualifies
    elig_2crew = email_mod._find_eligible_drivers_for_open_shift(
        res,
        day_idx=0,
        raw_shift="Morning",
        match_shift_type_only=True,
        vehicle_id="101",
        active_roster=[reg_pm, fill_pm_qual, fill_pm_solo],
        driver_email_map=emails,
    )
    assert [d.name for d, _, _ in elig_2crew] == ["FillInPMQual"]


def test_get_driver_email_map_uses_default_driver_email_domain_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 26 (M1): `_get_driver_email_map` synthesizes missing active-driver emails via `get_default_driver_email_domain()`."""
    monkeypatch.setattr(st, "session_state", AttrDict())
    devon = DriverProfile(
        name="Devon K.",
        shift_type="Morning",
        status="Active",
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        avail_days_per_wk=7,
    )

    monkeypatch.delenv("DEFAULT_DRIVER_EMAIL_DOMAIN", raising=False)
    default_map = email_mod._get_driver_email_map(
        custom_driver_emails={},
        drivers=[devon],
        read_session_state=False,
    )
    assert default_map["Devon K."] == "devonk@example.com"

    monkeypatch.setenv("DEFAULT_DRIVER_EMAIL_DOMAIN", "  @FleetHub.ORG ")
    env_map = email_mod._get_driver_email_map(
        custom_driver_emails={},
        drivers=[devon],
        read_session_state=False,
    )
    assert env_map["Devon K."] == "devonk@fleethub.org"

    explicit_map = email_mod._get_driver_email_map(
        custom_driver_emails={"Devon K.": "devon.custom@partner.io"},
        drivers=[devon],
        read_session_state=False,
    )
    assert explicit_map["Devon K."] == "devon.custom@partner.io"


def test_find_eligible_drivers_overlays_only_unavailable_days_from_stacked_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 27 (M2): Open-shift finder overlays only `blk_d.unavailable_days` while preserving authoritative active roster fields."""
    monkeypatch.setattr(st, "session_state", AttrDict())
    act_a = DriverProfile(
        name="DriverA",
        shift_type="Afternoon",
        status="Active",
        min_wkly=0,
        max_wkly=5,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
        avail_days_per_wk=7,
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        unavailable_days=[
            5
        ],  # Primary-block PTO day; must NOT bleed into stacked block
        two_person_qualified=True,
        is_fill_in=True,
    )
    act_b = DriverProfile(
        name="DriverB",
        shift_type="Morning",
        status="Active",
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        avail_days_per_wk=1,
        available_weekdays=[0],  # Sunday only
        unavailable_days=[],
        two_person_qualified=False,
        is_fill_in=False,
    )
    # Stale stacked block has inverted status, shift_type, 2-crew, weekdays, and is_fill_in,
    # plus block-specific unavailable_days=[2] for DriverA.
    stale_a = DriverProfile(
        name="DriverA",
        shift_type="Morning",
        status="Inactive",
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        avail_days_per_wk=1,
        available_weekdays=[1],
        unavailable_days=[2],
        two_person_qualified=False,
        is_fill_in=False,
    )
    stale_b = DriverProfile(
        name="DriverB",
        shift_type="Afternoon",
        status="Active",
        min_wkly=0,
        max_wkly=5,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
        avail_days_per_wk=7,
        available_weekdays=[0, 1, 2, 3, 4, 5, 6],
        unavailable_days=[],
        two_person_qualified=True,
        is_fill_in=True,
    )
    fleet = [
        VehicleSpec(vehicle_id="101", status="Active", shifts_per_day=2, crew_size=2),
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1),
    ]
    block_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        assignments=[],
        fleet=fleet,
        driver_profiles=[stale_a, stale_b],
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=date(2026, 11, 8)),  # Sunday
        config=SolverConfig(),
        grid_lookup={},
        driver_lookup={},
    )
    emails = {"DriverA": "a@example.com", "DriverB": "b@example.com"}

    # Day 0 (Sun) 2-crew Morning: DriverA eligible (active, cross-shift fill-in, 2-crew qualified);
    # DriverB excluded (authoritative two_person_qualified=False).
    elig_d0 = email_mod._find_eligible_drivers_for_open_shift(
        block_res,
        day_idx=0,
        raw_shift="Morning",
        match_shift_type_only=True,
        vehicle_id="101",
        active_roster=[act_a, act_b],
        driver_email_map=emails,
    )
    assert [d.name for d, _, _ in elig_d0] == ["DriverA"]
    ov_a = elig_d0[0][0]
    assert ov_a.status == "Active"
    assert ov_a.shift_type == "Afternoon"
    assert ov_a.two_person_qualified is True
    assert ov_a.is_fill_in is True
    assert ov_a.available_weekdays == [0, 1, 2, 3, 4, 5, 6]
    assert ov_a.unavailable_days == [2]

    # Day 1 (Mon) 1-crew Morning: DriverB excluded because authoritative available_weekdays=[0].
    elig_d1 = email_mod._find_eligible_drivers_for_open_shift(
        block_res,
        day_idx=1,
        raw_shift="Morning",
        match_shift_type_only=True,
        vehicle_id="102",
        active_roster=[act_a, act_b],
        driver_email_map=emails,
    )
    assert [d.name for d, _, _ in elig_d1] == ["DriverA"]

    # Day 2 (Tue) 2-crew Morning: DriverA excluded due to block-specific unavailable_days=[2].
    elig_d2 = email_mod._find_eligible_drivers_for_open_shift(
        block_res,
        day_idx=2,
        raw_shift="Morning",
        match_shift_type_only=True,
        vehicle_id="101",
        active_roster=[act_a, act_b],
        driver_email_map=emails,
    )
    assert elig_d2 == []

    # Day 5 (Fri) 2-crew Morning: DriverA eligible (act_a.unavailable_days=[5] does not leak).
    elig_d5 = email_mod._find_eligible_drivers_for_open_shift(
        block_res,
        day_idx=5,
        raw_shift="Morning",
        match_shift_type_only=True,
        vehicle_id="101",
        active_roster=[act_a, act_b],
        driver_email_map=emails,
    )
    assert [d.name for d, _, _ in elig_d5] == ["DriverA"]


# ==============================================================================
# 8. TASK 8: CROSS-BLOCK ELIGIBILITY, PAST-DATE BLOCKING & DELIVERY-STATUS LOGS
# ==============================================================================


def _make_dec11_cross_block_fixture() -> tuple[
    list[DriverProfile],
    dict[str, str],
    ScheduleResult,
    ScheduleResult,
    list[tuple[str, str, ScheduleResult, bool]],
]:
    """Builds Block 2 (Dec 9-22) and Block 3 (Dec 10-23) sharing Fri Dec 11."""
    drv_01 = _make_driver("Driver 01")
    drv_02 = _make_driver("Driver 02")
    drv_03 = _make_driver("Driver 03")
    roster = [drv_01, drv_02, drv_03]
    emails = {
        "Driver 01": "driver01@example.com",
        "Driver 02": "driver02@example.com",
        "Driver 03": "driver03@example.com",
    }

    # Block 2: Dec 9-22 -> day_idx=2 is Fri Dec 11
    b2_fleet = [
        VehicleSpec(vehicle_id="105", status="Active", shifts_per_day=2, crew_size=2)
    ]
    b2_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        assignments=[],
        fleet=b2_fleet,
        driver_profiles=roster,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=date(2026, 12, 9)),
        config=SolverConfig(),
        grid_lookup={
            (2, "105", "Morning"): "Driver 01",
            (2, "105", "Morning (Seat 2)"): "CALLED OUT: Driver 03",
        },
        driver_lookup={
            ("Driver 01", 2): ("Morning", "105"),
            ("Driver 02", 2): ("OFF", "—"),
            ("Driver 03", 2): ("CALLED OUT (Morning)", "105"),
        },
    )

    # Block 3: Dec 10-23 -> day_idx=1 is Fri Dec 11
    b3_fleet = [
        VehicleSpec(vehicle_id="763", status="Active", shifts_per_day=2, crew_size=1)
    ]
    b3_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        assignments=[],
        fleet=b3_fleet,
        driver_profiles=roster,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=date(2026, 12, 10)),
        config=SolverConfig(),
        grid_lookup={(1, "763", "Morning"): "OPEN (Unfilled)"},
        driver_lookup={
            ("Driver 01", 1): ("OFF", "—"),
            ("Driver 02", 1): ("OFF", "—"),
            ("Driver 03", 1): ("OFF", "—"),
        },
    )
    all_blks = [
        ("2026-12-09", "Block 2 (Dec 9–22)", b2_res, False),
        ("2026-12-10", "Block 3 (Dec 10–23)", b3_res, True),
    ]
    return roster, emails, b2_res, b3_res, all_blks


def test_open_shift_cross_block_excludes_working_and_called_out_driver_on_same_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Driver 01 working Dec 11 AM Van 105 in Block 2 (and Driver 03 called out on Dec 11 in Block 2)
    must be excluded from Block 3 Dec 11 AM OPEN Van 763 eligibility preview and broadcast,
    while respecting D-003 (no called-out attribution leaks).
    """
    roster, emails, _b2_res, b3_res, all_blks = _make_dec11_cross_block_fixture()
    fake_state = AttrDict({"email_dispatch_log": []})
    monkeypatch.setattr(st, "session_state", fake_state)
    monkeypatch.setattr(
        email_mod, "_persist_email_dispatch_log_safely", lambda _entry: None
    )

    eligible = email_mod._find_eligible_drivers_for_open_shift(
        b3_res,
        day_idx=1,
        raw_shift="Morning",
        match_shift_type_only=True,
        blocks_list=all_blks,
        vehicle_id="763",
        active_roster=roster,
        driver_email_map=emails,
    )
    assert [d.name for d, _, _ in eligible] == ["Driver 02"]

    sent_messages: list[EmailMessage] = []

    class _FakeSMTP:
        def __init__(self, _host: str, _port: int, timeout: int = 12) -> None:
            self.timeout = timeout

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

        def ehlo(self) -> None:
            return None

        def has_extn(self, name: str) -> bool:
            return name.lower() == "starttls"

        def starttls(self, context: Any = None) -> None:
            _ = context

        def login(self, _user: str, _pw: str) -> None:
            return None

        def send_message(self, msg: EmailMessage) -> None:
            sent_messages.append(msg)

    with patch.object(smtplib, "SMTP", _FakeSMTP):
        res = email_mod._notify_eligible_drivers_of_open_shift(
            b3_res,
            day_idx=1,
            vehicle_id="763",
            raw_shift="Morning",
            reason_context="Open Shift Coverage Needed",
            blocks_list=all_blks,
            today=date(2026, 12, 10),
            auth_context=_MGR_CTX,
            active_roster=roster,
            driver_email_map=emails,
            persisted_smtp_config={
                "host": "smtp.example.org",
                "port": 587,
                "user": "dispatch@example.org",
                "from_email": "dispatch@example.org",
            },
            ephemeral_smtp_password="test-smtp-password",
            update_session_state=True,
        )

    assert res["sent"] is True
    assert res["eligible_drivers"] == ["Driver 02"]
    assert res["recipients"] == ["driver02@example.com"]
    assert len(sent_messages) == 1
    assert sent_messages[0]["To"] == "driver02@example.com"
    body_text = sent_messages[0].get_content()
    assert "Driver 01" not in body_text
    assert "Driver 03" not in body_text
    assert "CALLED OUT" not in body_text
    assert "excused" not in body_text.lower()
    assert "medical" not in body_text.lower()


def test_open_shift_past_date_broadcast_fails_closed_zero_smtp_and_log_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Past-date open-shift broadcast must fail closed with `ValueError`, issuing 0 SMTP calls
    and 0 dispatch log writes (both session state and PostgreSQL/SQLite log store).
    """
    roster, emails, _b2_res, b3_res, all_blks = _make_dec11_cross_block_fixture()
    fake_state = AttrDict({"email_dispatch_log": []})
    monkeypatch.setattr(st, "session_state", fake_state)
    persisted_entries: list[dict[str, Any]] = []
    monkeypatch.setattr(
        email_mod,
        "_persist_email_dispatch_log_safely",
        lambda entry: persisted_entries.append(entry),
    )

    smtp_mock = MagicMock()
    monkeypatch.setattr(email_mod, "get_hub_today", lambda: date(2026, 12, 25))
    with (
        patch.object(smtplib, "SMTP", smtp_mock),
        patch.object(smtplib, "SMTP_SSL", smtp_mock),
        pytest.raises(ValueError, match="past date"),
    ):
        email_mod._notify_eligible_drivers_of_open_shift(
            b3_res,
            day_idx=1,  # 2026-12-11 < default get_hub_today() (2026-12-25)
            vehicle_id="763",
            raw_shift="Morning",
            reason_context="Open Shift Coverage Needed",
            blocks_list=all_blks,
            auth_context=_MGR_CTX,
            active_roster=roster,
            driver_email_map=emails,
            persisted_smtp_config={
                "host": "smtp.example.org",
                "port": 587,
                "user": "dispatch@example.org",
                "from_email": "dispatch@example.org",
            },
            ephemeral_smtp_password="test-smtp-password",
            update_session_state=True,
        )

    # Explicit today=date(2026, 12, 12) also blocks 2026-12-11
    with (
        patch.object(smtplib, "SMTP", smtp_mock),
        patch.object(smtplib, "SMTP_SSL", smtp_mock),
        pytest.raises(ValueError, match="past date"),
    ):
        email_mod._notify_eligible_drivers_of_open_shift(
            b3_res,
            day_idx=1,
            vehicle_id="763",
            raw_shift="Morning",
            reason_context="Open Shift Coverage Needed",
            blocks_list=all_blks,
            today=date(2026, 12, 12),
            auth_context=_MGR_CTX,
            active_roster=roster,
            driver_email_map=emails,
            persisted_smtp_config={
                "host": "smtp.example.org",
                "port": 587,
                "user": "dispatch@example.org",
                "from_email": "dispatch@example.org",
            },
            ephemeral_smtp_password="test-smtp-password",
            update_session_state=True,
        )

    smtp_mock.assert_not_called()
    assert fake_state["email_dispatch_log"] == []
    assert persisted_entries == []

    # Positive control: same-day broadcast (today == 2026-12-11) is allowed
    same_day_res = email_mod._notify_eligible_drivers_of_open_shift(
        b3_res,
        day_idx=1,
        vehicle_id="763",
        raw_shift="Morning",
        reason_context="Open Shift Coverage Needed",
        blocks_list=all_blks,
        today=date(2026, 12, 11),
        auth_context=_MGR_CTX,
        active_roster=roster,
        driver_email_map=emails,
        update_session_state=True,
    )
    assert same_day_res["mode"] == "prepared"
    assert same_day_res["eligible_drivers"] == ["Driver 02"]


def test_open_shift_sunday_availability_omission_positive_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tue-Sat driver is omitted on Sun Dec 13 & Sun Dec 20 while Sun-available driver is included."""
    monkeypatch.setattr(st, "session_state", AttrDict())
    tue_sat_drv = _make_driver("TueSatDrv", available_weekdays=[2, 3, 4, 5, 6])
    all_week_drv = _make_driver("AllWeekDrv", available_weekdays=[0, 1, 2, 3, 4, 5, 6])
    roster = [tue_sat_drv, all_week_drv]
    emails = {
        "TueSatDrv": "tuesat@example.com",
        "AllWeekDrv": "allweek@example.com",
    }
    sched = _make_mini_schedule(
        week1_start=date(2026, 12, 13),  # Sun Dec 13 (day 0), Sun Dec 20 (day 7)
        drivers=roster,
        driver_lookup={},
    )

    elig_dec13 = email_mod._find_eligible_drivers_for_open_shift(
        sched,
        day_idx=0,
        raw_shift="Morning",
        vehicle_id="101",
        active_roster=roster,
        driver_email_map=emails,
    )
    assert [d.name for d, _, _ in elig_dec13] == ["AllWeekDrv"]

    elig_dec20 = email_mod._find_eligible_drivers_for_open_shift(
        sched,
        day_idx=7,
        raw_shift="Morning",
        vehicle_id="101",
        active_roster=roster,
        driver_email_map=emails,
    )
    assert [d.name for d, _, _ in elig_dec20] == ["AllWeekDrv"]

    elig_tue_dec15 = email_mod._find_eligible_drivers_for_open_shift(
        sched,
        day_idx=2,
        raw_shift="Morning",
        vehicle_id="101",
        active_roster=roster,
        driver_email_map=emails,
    )
    assert [d.name for d, _, _ in elig_tue_dec15] == ["TueSatDrv", "AllWeekDrv"]


def test_open_shift_invalid_placeholder_sender_logs_error_and_missing_recipients_logs_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Invalid placeholder SMTP sender logs `delivery_status='error'` cleanly without crashing,
    while missing recipients log `delivery_status='skipped'`.
    """
    fake_state = AttrDict({"email_dispatch_log": []})
    monkeypatch.setattr(st, "session_state", fake_state)
    persisted_entries: list[dict[str, Any]] = []
    monkeypatch.setattr(
        email_mod,
        "_persist_email_dispatch_log_safely",
        lambda entry: persisted_entries.append(entry),
    )

    drv = _make_driver("AllWeekDrv")
    future_sched = _make_mini_schedule(
        week1_start=date(2026, 12, 27),
        drivers=[drv],
        driver_lookup={},
    )

    smtp_mock = MagicMock()
    with patch.object(smtplib, "SMTP", smtp_mock):
        err_res = email_mod._notify_eligible_drivers_of_open_shift(
            future_sched,
            day_idx=0,
            vehicle_id="101",
            raw_shift="Morning",
            today=date(2026, 12, 27),
            auth_context=_MGR_CTX,
            active_roster=[drv],
            driver_email_map={"AllWeekDrv": "allweek@example.com"},
            persisted_smtp_config={
                "host": "smtp.example.org",
                "port": 587,
                "user": "dispatch@example.org",
                "from_email": "invalid-placeholder-sender",
            },
            ephemeral_smtp_password="test-smtp-password",
            update_session_state=True,
        )

    smtp_mock.assert_not_called()
    assert err_res["sent"] is False
    assert err_res["mode"] == "error"
    assert err_res["log_entry"]["delivery_status"] == "error"
    assert persisted_entries[-1]["delivery_status"] == "error"

    skip_res = email_mod._notify_eligible_drivers_of_open_shift(
        future_sched,
        day_idx=0,
        vehicle_id="101",
        raw_shift="Morning",
        today=date(2026, 12, 27),
        auth_context=_MGR_CTX,
        active_roster=[drv],
        driver_email_map={"AllWeekDrv": ""},
        persisted_smtp_config={
            "host": "smtp.example.org",
            "port": 587,
            "user": "dispatch@example.org",
            "from_email": "dispatch@example.org",
        },
        ephemeral_smtp_password="test-smtp-password",
        update_session_state=True,
    )

    assert skip_res["sent"] is False
    assert skip_res["mode"] == "skipped"
    assert skip_res["recipients"] == []
    assert skip_res["log_entry"]["delivery_status"] == "skipped"
    assert persisted_entries[-1]["delivery_status"] == "skipped"
