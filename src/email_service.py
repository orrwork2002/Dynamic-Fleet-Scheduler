from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import smtplib
import ssl
import threading
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import streamlit as st
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from src import database as _database
from src.auth import AuthContext, _get_manager_auth_config, require_manager
from src.database import (
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    ActiveScheduleMetadataORM,
    EmailDispatchLogORM,
    get_db_session,
    init_db,
)
from src.guardrails import (
    _check_swap_request_consecutive_flag,
    _check_swap_request_qualification_flag,
    _evaluate_driver_consecutive_streak,
    _is_shift_giveaway_request,
    _is_time_off_request,
)
from src.history_store import run_async
from src.models import (
    DRIVER_EMAILS,
    MAX_CONSECUTIVE_DAYS_LIMIT,
    SHIFT_TIME_WINDOWS,
    DriverProfile,
    ScheduleResult,
    _get_vehicle_crew_size,
    _is_called_out_label,
    _is_driver_fill_in,
    _is_driver_two_person_qualified,
    _parse_shift_and_seat,
    get_default_driver_email_domain,
    get_hub_today,
    is_open_shift_entity,
    is_synthetic_slot_status,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
    normalize_raw_shift,
)

if TYPE_CHECKING:
    from src.swap_routes import SwapRequestResponse

logger = logging.getLogger(__name__)

_EMAIL_ADDRESS_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$"
)
_ALLOWED_TLS_PORTS: frozenset[int] = frozenset({465, 587, 25, 2525})
_ALLOWED_DELIVERY_STATUSES: frozenset[str] = frozenset(
    {"sent", "prepared", "skipped", "error"}
)


def _has_header_injection_chars(value: str) -> bool:
    return any(ch in value for ch in ("\r", "\n", "\x00"))


def _validate_recipient_email(raw_email: str) -> str:
    """Validates a single email address, rejecting comma/semicolon/CRLF header injection."""
    if _has_header_injection_chars(raw_email):
        raise ValueError(
            "Invalid email address: control characters (CR/LF/NUL) are not allowed."
        )
    if "," in raw_email or ";" in raw_email:
        raise ValueError(
            "Invalid email address: multiple addresses or delimiters are not allowed."
        )
    cleaned = raw_email.strip()
    if not cleaned or not _EMAIL_ADDRESS_RE.match(cleaned):
        raise ValueError(f"Invalid email address format: {cleaned!r}")
    return cleaned


def _validate_and_clean_recipients(recipients: Sequence[str]) -> list[str]:
    """
    Validates every non-empty recipient against comma/CRLF injection and malformed formats.
    Empty/whitespace-only entries are ignored; any invalid non-empty entry raises `ValueError`.
    """
    cleaned: set[str] = set()
    for raw in recipients:
        if raw is None:
            continue
        raw_str = str(raw)
        if not raw_str.strip():
            continue
        cleaned.add(_validate_recipient_email(raw_str))
    return sorted(cleaned)


def _sanitize_header_text(value: str, *, field_name: str) -> str:
    if _has_header_injection_chars(value):
        raise ValueError(f"Invalid {field_name}: CR/LF/NUL characters are not allowed.")
    return value


def _sanitize_smtp_error(exc: Exception, *, secret_values: Sequence[str] = ()) -> str:
    """Returns a concise, secret-redacted, single-line error summary suitable for DB/UI storage."""
    raw_msg = str(exc) or type(exc).__name__
    sanitized = re.sub(r"[\r\n\x00]+", " ", raw_msg).strip()
    for secret in secret_values:
        if secret and len(secret) >= 3:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    summary = (
        f"{type(exc).__name__}: {sanitized}"
        if sanitized != type(exc).__name__
        else sanitized
    )
    return summary[:300]


def _is_background_db_thread() -> bool:
    """Returns True when executing on the persistent `_bg_loop` database thread."""
    bg_thread = _database._bg_loop_thread
    return bg_thread is not None and threading.current_thread() is bg_thread


def _read_st_secret(key: str) -> Any:
    try:
        if key in st.secrets:
            return st.secrets[key]
    except (KeyError, FileNotFoundError, AttributeError, RuntimeError) as exc:
        logger.debug("Streamlit secrets unavailable while reading %s: %s", key, exc)
    return None


def _get_smtp_configuration(
    *,
    persisted_smtp_config: Mapping[str, Any] | None = None,
    ephemeral_smtp_password: str | None = None,
    read_session_state: bool = True,
) -> dict[str, Any]:
    """
    Resolves SMTP settings with strict security precedence:
      `st.secrets` > environment variables > DB `persisted_smtp_config` > built-in defaults.

    When `SMTP_PASSWORD` is supplied by `st.secrets` or environment variables, DB-persisted
    `host`/`port` values are ignored so a tampered DB row cannot redirect secret credentials
    to an untrusted SMTP server.

    Pass `persisted_smtp_config` / `ephemeral_smtp_password` (and/or `read_session_state=False`)
    when running off the Streamlit script thread (`_bg_loop` or `asyncio.to_thread`).
    """
    cfg: dict[str, Any] = {
        "host": "smtp.gmail.com",
        "port": 587,
        "user": "",
        "password": "",
        "from_email": "",
    }
    allow_session_read = read_session_state and not _is_background_db_thread()

    env_pw = (os.getenv("SMTP_PASSWORD") or "").strip()
    raw_sec_pw = _read_st_secret("SMTP_PASSWORD")
    sec_pw = str(raw_sec_pw).strip() if raw_sec_pw is not None else ""
    has_secret_or_env_password = bool(env_pw or sec_pw)

    # 1. Lowest precedence: DB-persisted non-secret settings (never password)
    if persisted_smtp_config is not None:
        db_smtp: Any = persisted_smtp_config
    elif allow_session_read:
        db_smtp = st.session_state.get("persisted_smtp_config", {})
    else:
        db_smtp = {}
    if isinstance(db_smtp, Mapping):
        if not has_secret_or_env_password:
            if db_smtp.get("host") and str(db_smtp["host"]).strip():
                cfg["host"] = str(db_smtp["host"]).strip()
            if db_smtp.get("port"):
                try:
                    cfg["port"] = int(db_smtp["port"])
                except (TypeError, ValueError):
                    logger.warning("Ignoring invalid DB SMTP port value.")
        if db_smtp.get("user") is not None and str(db_smtp.get("user", "")).strip():
            cfg["user"] = str(db_smtp["user"]).strip()
        if (
            db_smtp.get("from_email") is not None
            and str(db_smtp.get("from_email", "")).strip()
        ):
            cfg["from_email"] = str(db_smtp["from_email"]).strip()

    # 2. Environment variables override DB settings
    env_host = (os.getenv("SMTP_HOST") or "").strip()
    if env_host:
        cfg["host"] = env_host
    env_port = (os.getenv("SMTP_PORT") or "").strip()
    if env_port:
        cfg["port"] = int(env_port)
    env_user = (os.getenv("SMTP_USER") or "").strip()
    if env_user:
        cfg["user"] = env_user
    env_from = (os.getenv("SMTP_FROM") or "").strip()
    if env_from:
        cfg["from_email"] = env_from

    # 3. Highest precedence: `st.secrets` overrides env and DB settings
    sec_host = _read_st_secret("SMTP_HOST")
    if sec_host is not None and str(sec_host).strip():
        cfg["host"] = str(sec_host).strip()
    sec_port = _read_st_secret("SMTP_PORT")
    if sec_port is not None and str(sec_port).strip():
        cfg["port"] = int(sec_port)
    sec_user = _read_st_secret("SMTP_USER")
    if sec_user is not None and str(sec_user).strip():
        cfg["user"] = str(sec_user).strip()
    sec_from = _read_st_secret("SMTP_FROM")
    if sec_from is not None and str(sec_from).strip():
        cfg["from_email"] = str(sec_from).strip()

    # Resolve SMTP_PASSWORD strictly from st.secrets > env > explicit/ephemeral session password
    # (never from PostgreSQL-persisted active_schedule_metadata id=5).
    if ephemeral_smtp_password is not None:
        if str(ephemeral_smtp_password).strip():
            cfg["password"] = str(ephemeral_smtp_password).strip()
    elif allow_session_read:
        for session_pw_key in (
            "smtp_password",
            "SMTP_PASSWORD",
            "ephemeral_smtp_password",
        ):
            raw_session_pw = st.session_state.get(session_pw_key)
            if raw_session_pw is not None and str(raw_session_pw).strip():
                cfg["password"] = str(raw_session_pw).strip()
                break

    if env_pw:
        cfg["password"] = env_pw
    if sec_pw:
        cfg["password"] = sec_pw

    if not cfg["from_email"]:
        cfg["from_email"] = cfg["user"] or "dispatch.lead@example.com"
    return cfg


_get_smtp_config = _get_smtp_configuration


def _build_meta_upsert_stmt(
    session: AsyncSession,
    values: dict[str, Any],
    update_values: dict[str, Any],
) -> Any:
    """Constructs a dialect-aware `INSERT ... ON CONFLICT (id) DO UPDATE` for `ActiveScheduleMetadataORM`."""
    bind = session.get_bind()
    dialect_name = bind.dialect.name if bind is not None else "postgresql"
    if dialect_name == "sqlite":
        return (
            sqlite_insert(ActiveScheduleMetadataORM)
            .values(**values)
            .on_conflict_do_update(index_elements=["id"], set_=update_values)
        )
    return (
        pg_insert(ActiveScheduleMetadataORM)
        .values(**values)
        .on_conflict_do_update(index_elements=["id"], set_=update_values)
    )


async def save_smtp_configuration(
    smtp_config: dict[str, Any],
    *,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
) -> dict[str, Any]:
    """
    Manager-only write for non-secret SMTP settings in `ActiveScheduleMetadataORM` (`id=5`).
    Never persists `password` to PostgreSQL, locks row `id=5` with `SELECT ... FOR UPDATE`
    (or dialect-aware `ON CONFLICT DO UPDATE` upsert on first write), and never mutates
    `st.session_state` on the DB thread.
    """
    require_manager(auth_context)

    host = str(smtp_config.get("host", "")).strip()
    if (
        not host
        or _has_header_injection_chars(host)
        or any(ch.isspace() for ch in host)
    ):
        raise ValueError("Invalid SMTP host.")
    port = int(smtp_config.get("port", 587))
    if port not in _ALLOWED_TLS_PORTS:
        raise ValueError(
            f"Unsupported SMTP port {port}. Use a TLS-capable port ({sorted(_ALLOWED_TLS_PORTS)})."
        )
    user = str(smtp_config.get("user", "")).strip()
    if user:
        user = _validate_recipient_email(user)
    from_email = str(smtp_config.get("from_email", "")).strip()
    if from_email:
        from_email = _validate_recipient_email(from_email)

    sanitized_cfg: dict[str, Any] = {
        "host": host,
        "port": port,
        "user": user,
        "from_email": from_email or user,
    }

    async def _write(active_session: AsyncSession, *, owns_tx: bool) -> None:
        stmt = (
            select(ActiveScheduleMetadataORM)
            .where(ActiveScheduleMetadataORM.id == EMAIL_SETTINGS_META_ID)
            .with_for_update()
        )
        row = (await active_session.execute(stmt)).scalar_one_or_none()
        payload: dict[str, Any] = {}
        if row is not None and isinstance(row.grid_lookup_serialized, dict):
            raw_json = row.grid_lookup_serialized.get(PAYLOAD_JSON_KEY)
            if isinstance(raw_json, str) and raw_json:
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    payload = parsed
        payload["smtp_config"] = sanitized_cfg
        payload.pop("email_dispatch_log", None)
        encoded = {PAYLOAD_JSON_KEY: json.dumps(payload)}
        now_utc = datetime.now(UTC)
        if row is None:
            upsert_stmt = _build_meta_upsert_stmt(
                active_session,
                values={
                    "id": EMAIL_SETTINGS_META_ID,
                    "status": "EMAIL_SETTINGS",
                    "objective_value": 0.0,
                    "solve_time_seconds": 0.0,
                    "grid_lookup_serialized": encoded,
                    "driver_lookup_serialized": {},
                    "saved_at": now_utc,
                },
                update_values={
                    "status": "EMAIL_SETTINGS",
                    "objective_value": 0.0,
                    "solve_time_seconds": 0.0,
                    "grid_lookup_serialized": encoded,
                    "driver_lookup_serialized": {},
                    "saved_at": now_utc,
                },
            )
            await active_session.execute(upsert_stmt)
        else:
            row.grid_lookup_serialized = encoded
            row.saved_at = now_utc
            flag_modified(row, "grid_lookup_serialized")

        if owns_tx:
            await active_session.commit()
        else:
            await active_session.flush()

    if session is not None:
        await _write(session, owns_tx=False)
    else:
        await init_db()
        async with get_db_session() as db_session:
            await _write(db_session, owns_tx=True)

    return sanitized_cfg


async def append_email_dispatch_log(
    entry: dict[str, Any],
    *,
    session: AsyncSession | None = None,
) -> EmailDispatchLogORM:
    """
    Appends a single email dispatch event to `email_dispatch_logs` (`EmailDispatchLogORM`)
    without mutating `ActiveScheduleMetadataORM` `id=5`.
    """
    raw_status = str(entry.get("delivery_status") or "prepared").strip().lower()
    delivery_status = (
        raw_status if raw_status in _ALLOWED_DELIVERY_STATUSES else "error"
    )

    raw_ts = entry.get("created_at") or entry.get("timestamp")
    if isinstance(raw_ts, datetime):
        created_at = raw_ts if raw_ts.tzinfo is not None else raw_ts.replace(tzinfo=UTC)
    elif isinstance(raw_ts, str) and raw_ts.strip():
        try:
            parsed_ts = datetime.fromisoformat(raw_ts.strip())
            created_at = (
                parsed_ts
                if parsed_ts.tzinfo is not None
                else parsed_ts.replace(tzinfo=UTC)
            )
        except ValueError:
            created_at = datetime.now(UTC)
    else:
        created_at = datetime.now(UTC)

    err_summary = entry.get("error_summary")
    clean_err = str(err_summary)[:512] if err_summary else None

    log_row = EmailDispatchLogORM(
        created_at=created_at,
        category=str(entry.get("category") or "Alert")[:64],
        subject=str(entry.get("subject") or "")[:255],
        recipients=[str(r) for r in (entry.get("recipients") or [])],
        delivery_status=delivery_status,
        delivery_summary=str(entry.get("delivery") or "")[:512],
        error_summary=clean_err,
        body_preview=str(entry.get("body") or "")[:4000],
        gmail_url=str(entry.get("gmail_url") or ""),
        mailto_url=str(entry.get("mailto_url") or ""),
    )

    if session is not None:
        session.add(log_row)
        await session.flush()
        return log_row

    await init_db()
    async with get_db_session() as db_session:
        db_session.add(log_row)
        await db_session.commit()
        return log_row


async def load_recent_email_dispatch_logs(
    *,
    limit: int = 40,
    auth_context: AuthContext | None = None,
    session: AsyncSession | None = None,
) -> list[dict[str, Any]]:
    """
    Manager-only read of recent email dispatch events from `email_dispatch_logs`
    ordered newest-first (`created_at DESC, id DESC`). Returns JSON-safe dicts.
    """
    require_manager(auth_context)
    bounded_limit = max(1, min(int(limit), 200))

    async def _query(active_session: AsyncSession) -> list[dict[str, Any]]:
        stmt = (
            select(EmailDispatchLogORM)
            .order_by(
                EmailDispatchLogORM.created_at.desc(), EmailDispatchLogORM.id.desc()
            )
            .limit(bounded_limit)
        )
        rows = (await active_session.execute(stmt)).scalars().all()
        entries: list[dict[str, Any]] = []
        for row in rows:
            item = row.to_dict()
            ts_val = row.created_at
            if isinstance(ts_val, datetime):
                ts_utc = (
                    ts_val if ts_val.tzinfo is not None else ts_val.replace(tzinfo=UTC)
                )
                ts_iso = ts_utc.isoformat()
                item["timestamp"] = ts_iso
                item["created_at"] = ts_iso
            else:
                item["created_at"] = str(item.get("timestamp") or "")
            item["delivery_status"] = row.delivery_status
            item["error_summary"] = row.error_summary
            entries.append(item)
        return entries

    if session is not None:
        return await _query(session)

    await init_db()
    async with get_db_session() as db_session:
        return await _query(db_session)


def _get_driver_email_map(
    *,
    custom_driver_emails: Mapping[str, str] | None = None,
    drivers: Sequence[DriverProfile] | None = None,
    read_session_state: bool = True,
) -> dict[str, str]:
    """Returns the active driver name -> email dictionary (merging defaults with custom emails)."""
    allow_session_read = read_session_state and not _is_background_db_thread()
    base_map = dict(DRIVER_EMAILS)
    if custom_driver_emails is not None:
        custom_map: Any = custom_driver_emails
    elif allow_session_read:
        custom_map = st.session_state.get("custom_driver_emails", {})
    else:
        custom_map = {}

    if isinstance(custom_map, Mapping):
        for k, v in custom_map.items():
            if k and v is not None:
                base_map[str(k).strip()] = str(v).strip()

    driver_list: Sequence[Any]
    if drivers is not None:
        driver_list = drivers
    elif allow_session_read:
        driver_list = st.session_state.get("drivers", [])
    else:
        driver_list = ()

    default_domain = get_default_driver_email_domain()
    for d in driver_list:
        if d.name not in base_map:
            slug = re.sub(r"[^a-z0-9]", "", d.name.lower())
            base_map[d.name] = f"{slug}@{default_domain}"
    return base_map


def _build_gmail_and_mailto_links(
    recipients: list[str],
    subject: str,
    body: str,
) -> tuple[str, str]:
    """Builds 1-click Gmail Web Compose and standard `mailto:` URLs as an instant browser fallback."""
    to_joined = ",".join(r.strip() for r in recipients if r and "@" in r)
    gmail_url = (
        "https://mail.google.com/mail/?view=cm&fs=1"
        f"&to={quote(to_joined)}"
        f"&su={quote(subject)}"
        f"&body={quote(body)}"
    )
    mailto_url = (
        f"mailto:{quote(to_joined)}?subject={quote(subject)}&body={quote(body)}"
    )
    return gmail_url, mailto_url


def _deliver_smtp_message(smtp_cfg: dict[str, Any], msg: EmailMessage) -> None:
    """
    Delivers `msg` over verified TLS (`ssl.create_default_context()`):
    - Port 465: implicit TLS via `smtplib.SMTP_SSL(..., context=ctx)`.
    - Ports 587/25/2525: mandatory `STARTTLS` via `server.starttls(context=ctx)`.
    Refuses plaintext authentication or unsupported non-TLS ports.
    """
    host = str(smtp_cfg.get("host", "")).strip()
    if (
        not host
        or _has_header_injection_chars(host)
        or any(ch.isspace() for ch in host)
    ):
        raise ValueError("Invalid SMTP host.")
    port = int(smtp_cfg.get("port", 587))
    if port not in _ALLOWED_TLS_PORTS:
        raise ValueError(
            f"Refusing plaintext SMTP connection on unsupported port {port}; TLS is required."
        )

    user = str(smtp_cfg.get("user", "")).strip()
    # Gmail App Passwords are often pasted with spaces (e.g. "abcd efgh ijkl mnop"); strip spaces for auth
    raw_pw = str(smtp_cfg.get("password", "")).strip()
    pw = raw_pw.replace(" ", "") if "gmail" in host.lower() else raw_pw

    tls_context = ssl.create_default_context()

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=12, context=tls_context) as server:
            server.ehlo()
            if user and pw:
                server.login(user, pw)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=12) as server:
            server.ehlo()
            if not server.has_extn("starttls"):
                raise RuntimeError(
                    "SMTP server does not advertise STARTTLS; refusing plaintext authentication."
                )
            server.starttls(context=tls_context)
            server.ehlo()
            if user and pw:
                server.login(user, pw)
            server.send_message(msg)


def _persist_email_dispatch_log_safely(entry: dict[str, Any]) -> None:
    """Appends `entry` to `email_dispatch_logs` when called outside an active event loop."""
    try:
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is not None and running_loop.is_running():
            return
        run_async(append_email_dispatch_log(entry))
    except (SQLAlchemyError, RuntimeError, TimeoutError, OSError, ValueError) as exc:
        logger.warning("Failed to append email dispatch log to PostgreSQL: %s", exc)


def _send_hub_email_notification(
    recipients: list[str],
    subject: str,
    body: str,
    category: str = "Alert",
    *,
    persisted_smtp_config: Mapping[str, Any] | None = None,
    ephemeral_smtp_password: str | None = None,
    update_session_state: bool | None = None,
) -> dict[str, Any]:
    """
    Sends an email to `recipients` via SMTP if credentials are configured, appends the event
    to `email_dispatch_logs` (with JSON-safe ISO-8601 UTC timestamps only), optionally records
    it in `st.session_state.email_dispatch_log` on the script thread, and generates 1-click
    Gmail Web / `mailto:` compose links.
    """
    clean_subject = _sanitize_header_text(subject, field_name="subject")
    clean_recipients = _validate_and_clean_recipients(recipients)
    now_utc = datetime.now(UTC)
    timestamp_str = now_utc.isoformat()

    should_touch_session = (
        update_session_state if update_session_state is not None else True
    ) and not _is_background_db_thread()
    smtp_cfg = _get_smtp_configuration(
        persisted_smtp_config=persisted_smtp_config,
        ephemeral_smtp_password=ephemeral_smtp_password,
        read_session_state=should_touch_session,
    )
    gmail_url, mailto_url = _build_gmail_and_mailto_links(
        clean_recipients, clean_subject, body
    )

    def _record_entry(entry: dict[str, Any]) -> None:
        if should_touch_session:
            if "email_dispatch_log" not in st.session_state:
                st.session_state.email_dispatch_log = []
            st.session_state.email_dispatch_log.insert(0, entry)
        _persist_email_dispatch_log_safely(entry)

    if not clean_recipients:
        entry: dict[str, Any] = {
            "created_at": timestamp_str,
            "timestamp": timestamp_str,
            "category": category,
            "subject": clean_subject,
            "recipients": [],
            "delivery_status": "skipped",
            "delivery": "⚠️ Skipped (No valid recipient emails)",
            "error_summary": "No recipients",
            "body": body,
            "gmail_url": gmail_url,
            "mailto_url": mailto_url,
        }
        _record_entry(entry)
        return {
            "sent": False,
            "mode": "skipped",
            "recipients": [],
            "error": "No recipients",
            "gmail_url": gmail_url,
            "mailto_url": mailto_url,
            "log_entry": entry,
        }

    has_creds = bool(
        smtp_cfg.get("host") and smtp_cfg.get("user") and smtp_cfg.get("password")
    )
    if not has_creds:
        entry = {
            "created_at": timestamp_str,
            "timestamp": timestamp_str,
            "category": category,
            "subject": clean_subject,
            "recipients": clean_recipients,
            "delivery_status": "prepared",
            "delivery": "📋 Prepared (Enter Gmail/SMTP App Password in Email Settings for auto-send, or click 'Open in Gmail')",
            "error_summary": "SMTP credentials not configured",
            "body": body,
            "gmail_url": gmail_url,
            "mailto_url": mailto_url,
        }
        _record_entry(entry)
        return {
            "sent": False,
            "mode": "prepared",
            "recipients": clean_recipients,
            "error": "SMTP credentials not configured",
            "gmail_url": gmail_url,
            "mailto_url": mailto_url,
            "log_entry": entry,
        }

    raw_pw = str(smtp_cfg.get("password", "")).strip()
    secrets_to_redact = [raw_pw, raw_pw.replace(" ", "")] if raw_pw else []

    try:
        clean_from = _validate_recipient_email(str(smtp_cfg["from_email"]))
        msg = EmailMessage()
        msg["Subject"] = clean_subject
        msg["From"] = clean_from
        msg["To"] = ", ".join(clean_recipients)
        msg.set_content(body)

        _deliver_smtp_message(smtp_cfg, msg)

        entry = {
            "created_at": timestamp_str,
            "timestamp": timestamp_str,
            "category": category,
            "subject": clean_subject,
            "recipients": clean_recipients,
            "delivery_status": "sent",
            "delivery": f"✅ Sent via SMTP ({smtp_cfg['host']}:{smtp_cfg['port']})",
            "error_summary": None,
            "body": body,
            "gmail_url": gmail_url,
            "mailto_url": mailto_url,
        }
        _record_entry(entry)
        return {
            "sent": True,
            "mode": "smtp",
            "recipients": clean_recipients,
            "error": None,
            "gmail_url": gmail_url,
            "mailto_url": mailto_url,
            "log_entry": entry,
        }
    except (
        smtplib.SMTPException,
        ssl.SSLError,
        OSError,
        RuntimeError,
        ValueError,
    ) as exc:
        safe_err = _sanitize_smtp_error(exc, secret_values=secrets_to_redact)
        logger.warning("SMTP dispatch failed (%s): %s", category, safe_err)
        entry = {
            "created_at": timestamp_str,
            "timestamp": timestamp_str,
            "category": category,
            "subject": clean_subject,
            "recipients": clean_recipients,
            "delivery_status": "error",
            "delivery": f"❌ SMTP Error: {safe_err}",
            "error_summary": safe_err,
            "body": body,
            "gmail_url": gmail_url,
            "mailto_url": mailto_url,
        }
        _record_entry(entry)
        return {
            "sent": False,
            "mode": "error",
            "recipients": clean_recipients,
            "error": safe_err,
            "gmail_url": gmail_url,
            "mailto_url": mailto_url,
            "log_entry": entry,
        }


def _calendar_weekday_for_day_idx(block_res: ScheduleResult, day_idx: int) -> int:
    """Computes the Sun=0..Sat=6 weekday index from `cycle_dates.week1_start + day_idx`."""
    target_date = block_res.cycle_dates.week1_start + timedelta(days=day_idx)
    return (target_date.weekday() + 1) % 7


def _collect_busy_drivers_on_iso_date(
    blocks: Sequence[tuple[str, str, ScheduleResult, bool]],
    target_iso_date: str,
) -> set[str]:
    """
    Returns lowercase normalized names of drivers already working or called out on
    `target_iso_date` in any published schedule block of `blocks`.
    """
    busy_lower: set[str] = set()
    clean_iso = target_iso_date[:10]
    if not clean_iso:
        return busy_lower

    def _record_driver(raw_name: str) -> None:
        raw_clean = str(raw_name or "").strip()
        if not raw_clean:
            return
        busy_lower.add(raw_clean.lower())
        norm = normalize_driver_name(raw_clean).strip().lower()
        if norm:
            busy_lower.add(norm)

    for _, _, b_res, _ in blocks:
        matching_day_indices = {
            d_i
            for d_i, _, _, iso_val in b_res.cycle_dates.day_labels
            if str(iso_val or "").strip()[:10] == clean_iso
        }
        if not matching_day_indices:
            continue

        for (drv_key, d_i), entry in b_res.driver_lookup.items():
            if d_i not in matching_day_indices:
                continue
            if is_worked_driver_lookup_entry(entry) or _is_called_out_label(entry[0]):
                _record_driver(drv_key)

        for (d_i, _veh, _shf), occ in b_res.grid_lookup.items():
            if d_i not in matching_day_indices:
                continue
            if not is_synthetic_slot_status(occ):
                _record_driver(occ)
            elif _is_called_out_label(occ) and ":" in str(occ):
                _record_driver(str(occ).split(":", 1)[1])

    return busy_lower


def _find_eligible_drivers_for_open_shift(
    block_res: ScheduleResult,
    day_idx: int,
    raw_shift: str,
    match_shift_type_only: bool = True,
    blocks_list: list[tuple[str, str, ScheduleResult, bool]] | None = None,
    vehicle_id: str | None = None,
    *,
    active_roster: Sequence[DriverProfile] | None = None,
    driver_email_map: Mapping[str, str] | None = None,
    custom_driver_emails: Mapping[str, str] | None = None,
) -> list[tuple[DriverProfile, str, bool]]:
    """
    Finds active drivers who are OFF and available on `day_idx` for `raw_shift`.
    Filters candidates strictly against `active_roster` (when provided, or non-empty
    `st.session_state.drivers` on the Streamlit script thread) so removed drivers listed
    in stale stacked blocks are never emailed.
    Returns a list of `(DriverProfile, email_address, would_exceed_6_consec_days)`.
    """
    resolved_roster: Sequence[DriverProfile] | None = active_roster
    if resolved_roster is None and not _is_background_db_thread():
        raw_session_drivers = st.session_state.get("drivers")
        if isinstance(raw_session_drivers, (list, tuple)) and raw_session_drivers:
            resolved_roster = raw_session_drivers

    active_roster_lower: set[str] | None = None
    if resolved_roster is not None:
        active_roster_lower = {
            d.name.strip().lower()
            for d in resolved_roster
            if d.status.strip().lower() == "active"
        }

    candidate_drivers: list[DriverProfile] = []
    block_by_lower = {d.name.strip().lower(): d for d in block_res.driver_profiles}
    if resolved_roster is not None:
        for d_act in resolved_roster:
            if d_act.status.strip().lower() != "active":
                continue
            # Overlay only block-specific unavailable_days while keeping authoritative active profile fields
            blk_d = block_by_lower.get(d_act.name.strip().lower())
            candidate_drivers.append(
                replace(d_act, unavailable_days=list(blk_d.unavailable_days))
                if blk_d is not None
                else d_act
            )
    else:
        candidate_drivers = list(block_res.driver_profiles)

    email_map = (
        dict(driver_email_map)
        if driver_email_map is not None
        else _get_driver_email_map(
            custom_driver_emails=custom_driver_emails,
            drivers=candidate_drivers,
            read_session_state=custom_driver_emails is None,
        )
    )
    all_blks = blocks_list or [
        (
            block_res.cycle_dates.week1_start.isoformat(),
            f"Cycle: {block_res.cycle_dates.window_summary}",
            block_res,
            True,
        )
    ]
    blk_id = block_res.cycle_dates.week1_start.isoformat()
    target_iso_date = next(
        (
            str(iso_val or "").strip()[:10]
            for d_i, _, _, iso_val in block_res.cycle_dates.day_labels
            if d_i == day_idx
        ),
        (block_res.cycle_dates.week1_start + timedelta(days=day_idx)).isoformat(),
    )
    busy_on_target_date = _collect_busy_drivers_on_iso_date(all_blks, target_iso_date)
    eligible: list[tuple[DriverProfile, str, bool]] = []
    target_weekday = _calendar_weekday_for_day_idx(block_res, day_idx)

    active_fill_in_map: dict[str, bool] | None = (
        {d.name: bool(d.is_fill_in) for d in resolved_roster}
        if resolved_roster is not None
        else None
    )
    base_raw_shift = normalize_raw_shift(raw_shift)
    requires_two_person = bool(
        vehicle_id and _get_vehicle_crew_size(vehicle_id, result=block_res) == 2
    )
    for d in candidate_drivers:
        if d.status.strip().lower() != "active":
            continue
        if (
            active_roster_lower is not None
            and d.name.strip().lower() not in active_roster_lower
        ):
            continue
        is_fill_in = _is_driver_fill_in(
            d,
            result=block_res,
            fill_in_map_override=active_fill_in_map,
        )
        if match_shift_type_only and not is_fill_in and d.shift_type != base_raw_shift:
            continue
        if requires_two_person and not _is_driver_two_person_qualified(
            d, result=block_res
        ):
            continue
        cur_entry = block_res.driver_lookup.get((d.name, day_idx), ("OFF", "—"))
        if is_worked_driver_lookup_entry(cur_entry):
            continue
        if _is_called_out_label(cur_entry[0]):
            continue
        if (
            d.name.strip().lower() in busy_on_target_date
            or normalize_driver_name(d.name).strip().lower() in busy_on_target_date
        ):
            continue
        if target_weekday not in d.available_weekdays:
            continue
        if day_idx in d.unavailable_days:
            continue

        max_s, _ = _evaluate_driver_consecutive_streak(
            d.name,
            all_blks,
            target_block_week_of=blk_id,
            extra_work_days_in_target=[day_idx],
        )
        exceeds_6 = max_s > MAX_CONSECUTIVE_DAYS_LIMIT
        drv_email = email_map.get(d.name, "")
        eligible.append((d, drv_email, exceeds_6))

    return eligible


def _notify_eligible_drivers_of_open_shift(
    block_res: ScheduleResult,
    day_idx: int,
    vehicle_id: str,
    raw_shift: str,
    reason_context: str = "New Open Shift Posted",
    blocks_list: list[tuple[str, str, ScheduleResult, bool]] | None = None,
    *,
    today: date | None = None,
    auth_context: AuthContext | None = None,
    active_roster: Sequence[DriverProfile] | None = None,
    driver_email_map: Mapping[str, str] | None = None,
    custom_driver_emails: Mapping[str, str] | None = None,
    persisted_smtp_config: Mapping[str, Any] | None = None,
    ephemeral_smtp_password: str | None = None,
    update_session_state: bool | None = None,
) -> dict[str, Any]:
    """
    Manager-only broadcast: sends an Open Shift Available email alert to all eligible off-duty drivers
    (excluding drivers who would exceed 6 consecutive working days, or noting them).
    Blocks broadcasts for past calendar dates (`iso_dt < effective_today`) before any lookup or send.
    """
    require_manager(auth_context)

    day_labels = block_res.cycle_dates.day_labels
    _, wk_num, day_lbl, iso_dt = next(
        (d for d in day_labels if d[0] == day_idx),
        (
            day_idx,
            (day_idx // 7) + 1,
            f"Day {day_idx}",
            (block_res.cycle_dates.week1_start + timedelta(days=day_idx)).isoformat(),
        ),
    )
    effective_today = today if today is not None else get_hub_today()
    target_iso = str(iso_dt or "").strip()[:10]
    if not target_iso:
        raise ValueError(f"Cannot resolve calendar date for day_idx={day_idx}.")
    if date.fromisoformat(target_iso) < effective_today:
        raise ValueError(
            f"Cannot broadcast open shift alert for past date {target_iso} "
            f"(hub today is {effective_today.isoformat()})."
        )
    base_shf, _seat_num = _parse_shift_and_seat(raw_shift)
    eligible = _find_eligible_drivers_for_open_shift(
        block_res,
        day_idx=day_idx,
        raw_shift=base_shf,
        match_shift_type_only=True,
        blocks_list=blocks_list,
        vehicle_id=vehicle_id,
        active_roster=active_roster,
        driver_email_map=driver_email_map,
        custom_driver_emails=custom_driver_emails,
    )
    # Prefer drivers who do NOT exceed the 6-consecutive-day cap
    safe_eligible = [item for item in eligible if not item[2]]
    target_pool = safe_eligible if safe_eligible else eligible

    recipients = [em for _, em, _ in target_pool if em]
    driver_names = [d.name for d, _, _ in target_pool]
    _, _, human_hours = SHIFT_TIME_WINDOWS.get(base_shf, ("", "", raw_shift))

    subject = (
        f"🚐 Open {raw_shift} Shift Available: {day_lbl} ({iso_dt}) • Van {vehicle_id}"
    )
    body = (
        f"Hello Fleet Hub {raw_shift} Team ({', '.join(driver_names) or 'Available Drivers'}),\n\n"
        f"An open shift is now available to claim in the Fleet Hub Driver Portal:\n\n"
        f"• Date: {day_lbl} (Week {wk_num}, {iso_dt})\n"
        f"• Shift Window: {raw_shift} ({human_hours})\n"
        f"• Vehicle: Van {vehicle_id}\n"
        f"• Cycle Window: {block_res.cycle_dates.window_summary}\n"
        f"• Context: {reason_context}\n\n"
        "To claim this shift:\n"
        "1. Open the Fleet Hub Driver Portal and go to the '🔀 Shift Swap & Open Shift Portal' tab.\n"
        "2. Select your name and choose '★ OPEN SHIFTS'.\n"
        "3. Choose '➕ Pick Up Extra Shift' (or move an existing shift) and submit for manager approval.\n\n"
        "— Fleet Hub Dispatch"
    )
    res = _send_hub_email_notification(
        recipients=recipients,
        subject=subject,
        body=body,
        category="Open Shift Alert",
        persisted_smtp_config=persisted_smtp_config,
        ephemeral_smtp_password=ephemeral_smtp_password,
        update_session_state=update_session_state,
    )
    res["eligible_drivers"] = driver_names
    return res


def _notify_on_new_driver_request(
    req: SwapRequestResponse,
    blocks_list: list[tuple[str, str, ScheduleResult, bool]] | None = None,
    *,
    driver_email_map: Mapping[str, str] | None = None,
    custom_driver_emails: Mapping[str, str] | None = None,
    persisted_smtp_config: Mapping[str, Any] | None = None,
    ephemeral_smtp_password: str | None = None,
    update_session_state: bool | None = None,
) -> dict[str, Any]:
    """Emails Designated Managers (and any human trade partner) when a new request is submitted."""
    mgr_emails, _ = _get_manager_auth_config()
    email_map = (
        dict(driver_email_map)
        if driver_email_map is not None
        else _get_driver_email_map(
            custom_driver_emails=custom_driver_emails,
            read_session_state=(
                custom_driver_emails is None and update_session_state is not False
            ),
        )
    )
    recipients = list(mgr_emails)

    d1_em = email_map.get(req.driver1)
    if d1_em:
        recipients.append(d1_em)
    if (
        req.driver2
        and not is_open_shift_entity(req.driver2)
        and not _is_time_off_request(req.driver2, req.notes)
    ):
        d2_em = email_map.get(req.driver2)
        if d2_em:
            recipients.append(d2_em)

    req_type_str = (
        "Time Off / PTO Request"
        if _is_time_off_request(req.driver2, req.notes)
        else (
            "Shift Giveaway Request"
            if _is_shift_giveaway_request(req)
            else (
                "Open Shift Pickup"
                if req.openShiftRequestMode == "pickup"
                else "2-Way Shift Swap"
            )
        )
    )
    consec_flag = (
        _check_swap_request_consecutive_flag(req, blocks_list) if blocks_list else None
    )
    qual_flag = (
        _check_swap_request_qualification_flag(req, blocks_list)
        if blocks_list
        else None
    )
    flag_line = (
        f"\n⚠️ FATIGUE GUARDRAIL FLAG (>6 Consecutive Days): {consec_flag}\n"
        if consec_flag
        else ""
    )
    if qual_flag:
        flag_line += f"\n{qual_flag}\n"

    subject = f"📨 New {req_type_str} Submitted ({req.id}): {req.driver1} — Cycle {req.weekOf}"
    body = (
        f"A new {req_type_str} ({req.id}) has been submitted in the Fleet Hub Portal:\n\n"
        f"• Request ID: {req.id}\n"
        f"• Schedule Block (Week Of): {req.weekOf}\n"
        f"• Requesting Driver: {req.driver1} ({req.driver1Day} • {req.driver1Shift})\n"
        f"• Target / Partner: {req.driver2} ({req.driver2Day} • {req.driver2Shift})\n"
        f"• Notes: {req.notes}\n"
        f"{flag_line}\n"
        "Managers can review and approve or decline this request in the '🔀 Shift Swap Portal (Manager Queue)' tab."
    )
    return _send_hub_email_notification(
        recipients=recipients,
        subject=subject,
        body=body,
        category=f"New {req_type_str}",
        persisted_smtp_config=persisted_smtp_config,
        ephemeral_smtp_password=ephemeral_smtp_password,
        update_session_state=update_session_state,
    )


def send_status_notification_email(
    swap_req: Any,
    new_status: str,
    *,
    driver_email_map: Mapping[str, str] | None = None,
    custom_driver_emails: Mapping[str, str] | None = None,
    persisted_smtp_config: Mapping[str, Any] | None = None,
    ephemeral_smtp_password: str | None = None,
    update_session_state: bool | None = None,
) -> dict[str, Any]:
    """
    Dispatches a shift swap / open-shift pickup / Time-Off status notification email
    through `_send_hub_email_notification`, consolidating SMTP delivery, driver email
    resolution, and the live Email Dispatch Log in `src/email_service.py`.

    Accepts explicit email/SMTP snapshots so background worker threads (`asyncio.to_thread`)
    never read or mutate `st.session_state`.
    """
    driver1_raw = (getattr(swap_req, "driver1", "") or "").strip()
    driver2_raw = (getattr(swap_req, "driver2", "") or "").strip()
    notes = getattr(swap_req, "notes", "") or ""

    driver1 = normalize_driver_name(driver1_raw) if driver1_raw else ""
    driver2 = normalize_driver_name(driver2_raw) if driver2_raw else ""

    has_explicit_snapshot = any(
        snap is not None
        for snap in (
            driver_email_map,
            custom_driver_emails,
            persisted_smtp_config,
            ephemeral_smtp_password,
        )
    )
    effective_update_session = (
        update_session_state
        if update_session_state is not None
        else (not has_explicit_snapshot)
    )

    if driver_email_map is not None:
        email_map = dict(driver_email_map)
    else:
        email_map = _get_driver_email_map(
            custom_driver_emails=custom_driver_emails,
            drivers=() if not effective_update_session else None,
            read_session_state=effective_update_session,
        )
    recipient1 = email_map.get(driver1) or email_map.get(driver1_raw)
    has_partner = bool(
        driver2_raw
        and not is_open_shift_entity(driver2_raw)
        and not _is_time_off_request(driver2_raw, notes)
    )
    recipient2 = (
        (email_map.get(driver2) or email_map.get(driver2_raw)) if has_partner else None
    )

    recipients: list[str] = []
    if recipient1:
        recipients.append(recipient1)
    if recipient2 and recipient2 != recipient1:
        recipients.append(recipient2)

    req_id = getattr(swap_req, "id", "") or ""
    week_of = getattr(swap_req, "weekOf", "") or ""
    subject = f"Shift Request {req_id}: {new_status.upper()}"
    partner_greeting = f" & {driver2}" if has_partner else ""
    d1_day_display = getattr(swap_req, "driver1Day", None) or (
        f"Day {swap_req.driver1DayIdx}"
        if getattr(swap_req, "driver1DayIdx", None) is not None
        else "Pick Up Only (No Shift Given Up)"
    )
    d2_day_display = getattr(swap_req, "driver2Day", None) or (
        f"Day {swap_req.driver2DayIdx}"
        if getattr(swap_req, "driver2DayIdx", None) is not None
        else ""
    )
    cycle_clause = f" for cycle {week_of}" if week_of else ""
    body = (
        f"Hi {driver1}{partner_greeting},\n\n"
        f"Your shift request ({req_id}){cycle_clause} has been marked as {new_status.upper()} by dispatch.\n\n"
        f"• Driver 1 ({driver1}): {d1_day_display} – {getattr(swap_req, 'driver1Shift', '')}\n"
        f"• Driver 2 / Slot ({driver2_raw}): {d2_day_display} – {getattr(swap_req, 'driver2Shift', '')}\n"
        f"• Details / Vehicles: {notes}\n\n"
        "If you have questions, please reach out to dispatch."
    )

    res = _send_hub_email_notification(
        recipients=recipients,
        subject=subject,
        body=body,
        category=f"Request {new_status}",
        persisted_smtp_config=persisted_smtp_config,
        ephemeral_smtp_password=ephemeral_smtp_password,
        update_session_state=effective_update_session,
    )
    if not recipients:
        res["error"] = f"No email mapped for driver: {driver1_raw}"
    return res


_notify_on_swap_status_change = send_status_notification_email
