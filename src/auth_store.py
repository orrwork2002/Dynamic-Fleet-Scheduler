"""Asynchronous PostgreSQL repository for shared app passcode and driver PIN credentials."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.database import (
    AppSecuritySettingsORM,
    DriverPinORM,
    DriverProfileORM,
    get_db_session,
    init_db,
)
from src.models import normalize_driver_name

logger = logging.getLogger(__name__)

# Scrypt parameters balanced for strong offline resistance and laptop portability
SCRYPT_N: int = 2**14
SCRYPT_R: int = 8
SCRYPT_P: int = 1
SCRYPT_DKLEN: int = 32
SCRYPT_MAXMEM: int = 64 * 1024 * 1024
SCRYPT_SALT_BYTES: int = 16

MIN_PASSCODE_LENGTH: int = 4
MAX_PASSCODE_LENGTH: int = 128
# ASCII digits only so non-ASCII Unicode numerals (e.g. Arabic-Indic) are rejected
DRIVER_PIN_PATTERN: re.Pattern[str] = re.compile(r"^[0-9]{4,6}$")

# Common keypad patterns and well-known guessable PINs rejected on registration/reset
_COMMON_WEAK_DRIVER_PINS: frozenset[str] = frozenset(
    {
        "2580",
        "0852",
        "1379",
        "1973",
        "2468",
        "8642",
        "1357",
        "7531",
        "1004",
        "1010",
        "2000",
        "1999",
        "2020",
        "2024",
        "2025",
        "2026",
        "6969",
        "1112",
        "0001",
        "0007",
        "12340",
        "123450",
    }
)

# A Manager "clear" keeps the `driver_pins` row with this marker instead of deleting it, so
# `pin_version` keeps counting up across clear -> re-register. Deleting the row restarted the
# next registration at version 1, which let a session verified against the old version-1 PIN
# match again. The marker is not a valid `scrypt$...` hash, so `verify_secret` always rejects it.
CLEARED_DRIVER_PIN_HASH: str = "cleared$"


class AuthorizationError(PermissionError):
    """Raised when a caller lacks the role or verification state required for an action."""


class PasscodeNotConfiguredError(RuntimeError):
    """Raised when the shared app passcode is neither seeded in DB nor configured via secrets/env."""


class DriverPinAlreadySetError(RuntimeError):
    """Raised when self-registration attempts to overwrite an existing Driver PIN."""


class DriverPinNotSetError(LookupError):
    """Raised when a Driver PIN operation requires an existing PIN that has not been registered."""


@dataclass(slots=True, frozen=True)
class PasscodeRecord:
    """Non-secret metadata for the shared app entry passcode."""

    passcode_version: int
    updated_by: str
    updated_at: datetime | None


@dataclass(slots=True, frozen=True)
class DriverPinStatus:
    """Non-secret registration metadata for an individual driver's personal PIN."""

    driver_name: str
    has_pin: bool
    pin_version: int | None
    updated_at: datetime | None
    reset_by: str | None


def validate_app_passcode_format(passcode: str) -> str:
    """Validates and strips a shared app entry passcode."""
    cleaned = str(passcode or "").strip()
    if len(cleaned) < MIN_PASSCODE_LENGTH or len(cleaned) > MAX_PASSCODE_LENGTH:
        raise ValueError(
            f"Shared app passcode must be between {MIN_PASSCODE_LENGTH} and "
            f"{MAX_PASSCODE_LENGTH} characters."
        )
    return cleaned


def _is_weak_driver_pin(cleaned: str) -> bool:
    """Returns True for trivial/guessable 4–6 digit PINs (repeated, sequential, paired, keypad)."""
    if cleaned in _COMMON_WEAK_DRIVER_PINS:
        return True
    # All identical digits (e.g., 0000, 1111, 999999)
    if len(set(cleaned)) == 1:
        return True
    # Strictly ascending or descending sequential digits (e.g., 1234, 4321, 56789, 654321)
    diffs = {int(cleaned[i + 1]) - int(cleaned[i]) for i in range(len(cleaned) - 1)}
    if diffs in ({1}, {-1}):
        return True
    # Repeating 2-digit or 3-digit cycle (e.g., 1212, 121212, 123123)
    if len(cleaned) % 2 == 0 and cleaned == cleaned[:2] * (len(cleaned) // 2):
        return True
    if len(cleaned) == 6 and cleaned[:3] == cleaned[3:]:
        return True
    # Paired repeated digits (e.g., 1122, 0011, 112233)
    return len(cleaned) % 2 == 0 and all(
        cleaned[i] == cleaned[i + 1] for i in range(0, len(cleaned), 2)
    )


def validate_driver_pin_format(pin: str) -> str:
    """
    Validates that a personal Driver PIN is strictly 4 to 6 ASCII digits and not a
    trivial/guessable pattern (e.g., 0000, 1111, 1234, 4321, 1212, 1122, 2580).
    """
    cleaned = str(pin or "").strip()
    if not DRIVER_PIN_PATTERN.fullmatch(cleaned):
        raise ValueError("Driver PIN must be 4 to 6 digits.")
    if _is_weak_driver_pin(cleaned):
        raise ValueError(
            "Driver PIN is too easy to guess. Avoid repeated digits (e.g. 0000, 1111, 1122, "
            "1212), sequential numbers (e.g. 1234, 4321), or common keypad patterns (e.g. 2580)."
        )
    return cleaned


def hash_secret(plaintext: str, *, salt_hex: str | None = None) -> tuple[str, str]:
    """Derives a salted scrypt hash formatted as `scrypt$<n>$<r>$<p>$<digest_hex>`."""
    if not plaintext:
        raise ValueError("Secret value cannot be empty.")
    effective_salt_hex = salt_hex if salt_hex is not None else secrets.token_hex(SCRYPT_SALT_BYTES)
    salt_bytes = bytes.fromhex(effective_salt_hex)
    digest = hashlib.scrypt(
        plaintext.encode("utf-8"),
        salt=salt_bytes,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        maxmem=SCRYPT_MAXMEM,
        dklen=SCRYPT_DKLEN,
    )
    encoded_hash = f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${digest.hex()}"
    return encoded_hash, effective_salt_hex


def verify_secret(plaintext: str, stored_hash: str, salt_hex: str) -> bool:
    """Verifies `plaintext` against a stored salted scrypt hash in constant time."""
    if not plaintext or not stored_hash or not salt_hex:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 5 or parts[0] != "scrypt":
        return False
    try:
        n_val = int(parts[1])
        r_val = int(parts[2])
        p_val = int(parts[3])
        expected_hex = parts[4]
        salt_bytes = bytes.fromhex(salt_hex)
        expected_bytes = bytes.fromhex(expected_hex)
        if n_val <= 0 or r_val <= 0 or p_val <= 0 or not expected_bytes:
            return False
        computed = hashlib.scrypt(
            plaintext.encode("utf-8"),
            salt=salt_bytes,
            n=n_val,
            r=r_val,
            p=p_val,
            maxmem=SCRYPT_MAXMEM,
            dklen=len(expected_bytes),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(computed.hex(), expected_hex)


def _canonicalize_driver_name(driver_name: str) -> str:
    cleaned = normalize_driver_name(str(driver_name or "")).strip()
    if not cleaned:
        raise ValueError("Driver name cannot be empty.")
    return cleaned


def _to_passcode_record(row: AppSecuritySettingsORM) -> PasscodeRecord:
    return PasscodeRecord(
        passcode_version=int(row.passcode_version),
        updated_by=row.updated_by,
        updated_at=row.updated_at,
    )


def _is_cleared_driver_pin(row: DriverPinORM) -> bool:
    return row.pin_hash == CLEARED_DRIVER_PIN_HASH


def _to_driver_pin_status(row: DriverPinORM) -> DriverPinStatus:
    if _is_cleared_driver_pin(row):
        return DriverPinStatus(
            driver_name=row.driver_name,
            has_pin=False,
            pin_version=None,
            updated_at=row.updated_at,
            reset_by=row.reset_by,
        )
    return DriverPinStatus(
        driver_name=row.driver_name,
        has_pin=True,
        pin_version=int(row.pin_version),
        updated_at=row.updated_at,
        reset_by=row.reset_by,
    )


async def get_app_passcode_record(
    *,
    session: AsyncSession | None = None,
) -> PasscodeRecord | None:
    """Loads non-secret metadata for the shared app entry passcode (`id=1`)."""

    async def _run(db: AsyncSession) -> PasscodeRecord | None:
        row = await db.get(AppSecuritySettingsORM, 1)
        return _to_passcode_record(row) if row is not None else None

    if session is not None:
        return await _run(session)
    await init_db()
    async with get_db_session() as db:
        return await _run(db)


async def get_current_passcode_version(
    *,
    session: AsyncSession | None = None,
) -> int | None:
    """Returns the authoritative `passcode_version` from `app_security_settings`, or `None`."""
    record = await get_app_passcode_record(session=session)
    return record.passcode_version if record is not None else None


async def ensure_app_passcode_seeded(
    initial_passcode: str | None,
    *,
    updated_by: str = "system",
    session: AsyncSession | None = None,
) -> PasscodeRecord:
    """
    Ensures `app_security_settings(id=1)` exists without overwriting an existing passcode.
    Fails closed with `PasscodeNotConfiguredError` when unseeded and `initial_passcode` is unset.
    """

    async def _run(db: AsyncSession) -> PasscodeRecord:
        stmt = (
            select(AppSecuritySettingsORM)
            .where(AppSecuritySettingsORM.id == 1)
            .with_for_update()
        )
        existing = (await db.execute(stmt)).scalars().first()
        if existing is not None:
            return _to_passcode_record(existing)

        if not initial_passcode or not initial_passcode.strip():
            raise PasscodeNotConfiguredError(
                "Shared app passcode is not configured. Set APP_ACCESS_PASSCODE in "
                "environment variables or .streamlit/secrets.toml (or enable DEV_DEMO_AUTH=true locally)."
            )

        clean_passcode = validate_app_passcode_format(initial_passcode)
        encoded_hash, salt_hex = hash_secret(clean_passcode)
        now_utc = datetime.now(UTC)
        new_row = AppSecuritySettingsORM(
            id=1,
            passcode_hash=encoded_hash,
            passcode_salt=salt_hex,
            passcode_version=1,
            updated_by=updated_by.strip() or "system",
            updated_at=now_utc,
        )
        try:
            async with db.begin_nested():
                db.add(new_row)
                await db.flush()
        except IntegrityError:
            # Another concurrent startup transaction inserted the singleton row first
            raced = await db.get(AppSecuritySettingsORM, 1)
            if raced is None:
                raise
            return _to_passcode_record(raced)

        if session is None:
            await db.commit()
        return _to_passcode_record(new_row)

    if session is not None:
        return await _run(session)
    await init_db()
    async with get_db_session() as db:
        return await _run(db)


async def verify_app_passcode(
    candidate: str,
    *,
    session: AsyncSession | None = None,
) -> tuple[bool, int | None]:
    """Verifies a candidate passcode against `app_security_settings(id=1)` in constant time."""

    async def _run(db: AsyncSession) -> tuple[bool, int | None]:
        row = await db.get(AppSecuritySettingsORM, 1)
        if row is None:
            return (False, None)
        cleaned = str(candidate or "").strip()
        is_valid = verify_secret(cleaned, row.passcode_hash, row.passcode_salt)
        return (is_valid, int(row.passcode_version))

    if session is not None:
        return await _run(session)
    await init_db()
    async with get_db_session() as db:
        return await _run(db)


async def rotate_app_passcode(
    new_passcode: str,
    *,
    updated_by: str,
    session: AsyncSession | None = None,
) -> PasscodeRecord:
    """
    Locks `app_security_settings(id=1)` with `SELECT ... FOR UPDATE`, replaces the salted
    scrypt hash, and atomically increments `passcode_version` to invalidate open sessions.
    """
    clean_passcode = validate_app_passcode_format(new_passcode)
    actor = str(updated_by or "").strip()
    if not actor:
        raise ValueError("updated_by actor is required when rotating the shared app passcode.")

    encoded_hash, salt_hex = hash_secret(clean_passcode)
    now_utc = datetime.now(UTC)

    async def _run(db: AsyncSession) -> PasscodeRecord:
        stmt = (
            select(AppSecuritySettingsORM)
            .where(AppSecuritySettingsORM.id == 1)
            .with_for_update()
        )
        row = (await db.execute(stmt)).scalars().first()
        if row is not None:
            row.passcode_hash = encoded_hash
            row.passcode_salt = salt_hex
            row.passcode_version = int(row.passcode_version) + 1
            row.updated_by = actor
            row.updated_at = now_utc
        else:
            row = AppSecuritySettingsORM(
                id=1,
                passcode_hash=encoded_hash,
                passcode_salt=salt_hex,
                passcode_version=1,
                updated_by=actor,
                updated_at=now_utc,
            )
            db.add(row)

        await db.flush()
        if session is None:
            await db.commit()
        logger.info(
            "Shared app passcode rotated by %s to passcode_version=%s",
            actor,
            row.passcode_version,
        )
        return _to_passcode_record(row)

    if session is not None:
        return await _run(session)
    await init_db()
    async with get_db_session() as db:
        return await _run(db)


async def _require_active_roster_driver(
    db: AsyncSession,
    canonical: str,
    *,
    for_update: bool = False,
) -> DriverProfileORM:
    """
    Verifies in-transaction that `canonical` exists in `driver_profiles` with active status.
    Locks `DriverProfileORM` before `DriverPinORM` when `for_update=True` to preserve the
    canonical lock order across roster and PIN transactions.
    """
    stmt = select(DriverProfileORM).where(
        func.lower(DriverProfileORM.name) == canonical.lower()
    )
    if for_update:
        stmt = stmt.with_for_update()
    profile = (await db.execute(stmt)).scalars().first()
    if profile is None or str(profile.status or "").strip().lower() != "active":
        raise AuthorizationError(
            f"Driver PIN access is only available for active roster drivers ({canonical} is not active)."
        )
    return profile


async def get_driver_pin_status(
    driver_name: str,
    *,
    require_active_roster: bool = False,
    session: AsyncSession | None = None,
) -> DriverPinStatus:
    """
    Returns non-secret PIN registration status for `driver_name`.
    Remains read-only on `driver_pins` by default so roster reloads never hide stored PIN rows;
    when `require_active_roster=True`, also verifies active `driver_profiles` membership in-tx.
    """
    canonical = _canonicalize_driver_name(driver_name)

    async def _run(db: AsyncSession) -> DriverPinStatus:
        if require_active_roster:
            await _require_active_roster_driver(db, canonical, for_update=False)
        stmt = select(DriverPinORM).where(func.lower(DriverPinORM.driver_name) == canonical.lower())
        row = (await db.execute(stmt)).scalars().first()
        if row is None:
            return DriverPinStatus(
                driver_name=canonical,
                has_pin=False,
                pin_version=None,
                updated_at=None,
                reset_by=None,
            )
        return _to_driver_pin_status(row)

    if session is not None:
        return await _run(session)
    await init_db()
    async with get_db_session() as db:
        return await _run(db)


async def list_driver_pin_statuses(
    *,
    session: AsyncSession | None = None,
) -> list[DriverPinStatus]:
    """Lists non-secret PIN registration metadata for all registered drivers."""

    async def _run(db: AsyncSession) -> list[DriverPinStatus]:
        stmt = select(DriverPinORM).order_by(DriverPinORM.driver_name)
        rows = (await db.execute(stmt)).scalars().all()
        return [_to_driver_pin_status(r) for r in rows if not _is_cleared_driver_pin(r)]

    if session is not None:
        return await _run(session)
    await init_db()
    async with get_db_session() as db:
        return await _run(db)


async def set_driver_pin_if_unset(
    driver_name: str,
    pin: str,
    *,
    session: AsyncSession | None = None,
) -> DriverPinStatus:
    """
    Conditionally registers a driver's initial 4–6 digit PIN.
    Refuses to overwrite an existing PIN (including under concurrent races) so only
    a Dispatch Manager reset can clear or replace an already-registered Driver PIN.
    """
    canonical = _canonicalize_driver_name(driver_name)
    clean_pin = validate_driver_pin_format(pin)
    encoded_hash, salt_hex = hash_secret(clean_pin)
    now_utc = datetime.now(UTC)

    async def _run(db: AsyncSession) -> DriverPinStatus:
        profile = await _require_active_roster_driver(db, canonical, for_update=True)
        roster_name = profile.name
        stmt = (
            select(DriverPinORM)
            .where(func.lower(DriverPinORM.driver_name) == roster_name.lower())
            .with_for_update()
        )
        existing = (await db.execute(stmt)).scalars().first()
        if existing is not None and not _is_cleared_driver_pin(existing):
            raise DriverPinAlreadySetError(
                f"A personal PIN is already registered for {roster_name}. "
                "Ask a Dispatch Manager to reset it."
            )

        if existing is not None:
            # Re-registering after a Manager clear: continue the version sequence so no
            # session verified before the clear can match the new PIN's version.
            existing.pin_hash = encoded_hash
            existing.pin_salt = salt_hex
            existing.pin_version = int(existing.pin_version) + 1
            existing.updated_at = now_utc
            existing.reset_by = None
            await db.flush()
            if session is None:
                await db.commit()
            logger.info(
                "Registered Driver PIN for %s after a reset (pin_version=%s)",
                roster_name,
                existing.pin_version,
            )
            return _to_driver_pin_status(existing)

        row = DriverPinORM(
            driver_name=roster_name,
            pin_hash=encoded_hash,
            pin_salt=salt_hex,
            pin_version=1,
            created_at=now_utc,
            updated_at=now_utc,
            reset_by=None,
        )
        try:
            async with db.begin_nested():
                db.add(row)
                await db.flush()
        except IntegrityError as exc:
            # Catches both exact-case PK and case-variant uq_driver_pins_lower_name races
            raise DriverPinAlreadySetError(
                f"A personal PIN is already registered for {roster_name}. "
                "Ask a Dispatch Manager to reset it."
            ) from exc

        if session is None:
            await db.commit()
        logger.info("Registered initial Driver PIN for %s", roster_name)
        return _to_driver_pin_status(row)

    if session is not None:
        return await _run(session)
    await init_db()
    async with get_db_session() as db:
        return await _run(db)


async def verify_driver_pin(
    driver_name: str,
    pin: str,
    *,
    session: AsyncSession | None = None,
) -> tuple[bool, int | None]:
    """Verifies a driver's candidate PIN against `driver_pins` in constant time."""
    canonical = _canonicalize_driver_name(driver_name)
    cleaned = str(pin or "").strip()

    async def _run(db: AsyncSession) -> tuple[bool, int | None]:
        await _require_active_roster_driver(db, canonical, for_update=False)
        stmt = select(DriverPinORM).where(func.lower(DriverPinORM.driver_name) == canonical.lower())
        row = (await db.execute(stmt)).scalars().first()
        if row is None or _is_cleared_driver_pin(row):
            return (False, None)
        is_valid = verify_secret(cleaned, row.pin_hash, row.pin_salt)
        return (is_valid, int(row.pin_version))

    if session is not None:
        return await _run(session)
    await init_db()
    async with get_db_session() as db:
        return await _run(db)


async def reset_driver_pin(
    driver_name: str,
    *,
    reset_by: str,
    new_pin: str | None = None,
    session: AsyncSession | None = None,
) -> DriverPinStatus:
    """
    Resets a driver's PIN on behalf of a Dispatch Manager.
    - When `new_pin` is `None` (default), replaces the stored hash with
      `CLEARED_DRIVER_PIN_HASH` and increments `pin_version`, so the driver can self-register
      a fresh 4–6 digit PIN on next access. The row is kept (not deleted) so versions never
      repeat and every session verified against an earlier PIN stays stale.
    - When `new_pin` is provided, replaces the hash with a fresh salt and increments `pin_version`.
    """
    canonical = _canonicalize_driver_name(driver_name)
    actor = str(reset_by or "").strip()
    if not actor:
        raise ValueError("reset_by actor is required when resetting a Driver PIN.")

    now_utc = datetime.now(UTC)
    encoded_hash: str | None = None
    salt_hex: str | None = None
    if new_pin is not None:
        clean_pin = validate_driver_pin_format(new_pin)
        encoded_hash, salt_hex = hash_secret(clean_pin)

    async def _run(db: AsyncSession) -> DriverPinStatus:
        stmt = (
            select(DriverPinORM)
            .where(func.lower(DriverPinORM.driver_name) == canonical.lower())
            .with_for_update()
        )
        existing = (await db.execute(stmt)).scalars().first()

        if new_pin is None:
            if existing is not None and not _is_cleared_driver_pin(existing):
                existing.pin_hash = CLEARED_DRIVER_PIN_HASH
                existing.pin_salt = ""
                existing.pin_version = int(existing.pin_version) + 1
                existing.updated_at = now_utc
                existing.reset_by = actor
                await db.flush()
            if session is None:
                await db.commit()
            logger.info("Cleared Driver PIN for %s (reset_by=%s)", canonical, actor)
            return DriverPinStatus(
                driver_name=canonical,
                has_pin=False,
                pin_version=None,
                updated_at=now_utc,
                reset_by=actor,
            )

        if encoded_hash is None or salt_hex is None:
            raise RuntimeError("Driver PIN hash derivation failed.")
        if existing is not None:
            existing.pin_hash = encoded_hash
            existing.pin_salt = salt_hex
            existing.pin_version = int(existing.pin_version) + 1
            existing.updated_at = now_utc
            existing.reset_by = actor
            row = existing
        else:
            row = DriverPinORM(
                driver_name=canonical,
                pin_hash=encoded_hash,
                pin_salt=salt_hex,
                pin_version=1,
                created_at=now_utc,
                updated_at=now_utc,
                reset_by=actor,
            )
            try:
                async with db.begin_nested():
                    db.add(row)
                    await db.flush()
            except IntegrityError:
                # Concurrent insert won on PK or uq_driver_pins_lower_name; lock and overwrite
                raced = (await db.execute(stmt)).scalars().first()
                if raced is None:
                    raise
                raced.pin_hash = encoded_hash
                raced.pin_salt = salt_hex
                raced.pin_version = int(raced.pin_version) + 1
                raced.updated_at = now_utc
                raced.reset_by = actor
                row = raced

        await db.flush()
        if session is None:
            await db.commit()
        logger.info(
            "Reset Driver PIN for %s to pin_version=%s (reset_by=%s)",
            canonical,
            row.pin_version,
            actor,
        )
        return _to_driver_pin_status(row)

    if session is not None:
        return await _run(session)
    await init_db()
    async with get_db_session() as db:
        return await _run(db)


async def clear_driver_pin_in_session(
    session: AsyncSession,
    driver_name: str,
    *,
    reset_by: str,
) -> DriverPinStatus:
    """
    Revokes `driver_name`'s personal PIN inside an existing DB transaction by
    replacing `pin_hash` with `CLEARED_DRIVER_PIN_HASH` and bumping `pin_version`.
    Flushes without committing so the caller preserves single-transaction atomicity.
    """
    return await reset_driver_pin(
        driver_name,
        reset_by=reset_by,
        new_pin=None,
        session=session,
    )
