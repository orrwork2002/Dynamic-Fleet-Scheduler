"""Canonical UTC datetime normalization and DB read coercion helpers.

Pure stdlib leaf module with zero `streamlit`, SQLAlchemy, or `src.*` imports so
attendance, swap-route, and performance persistence layers share one owner for
UTC timestamp handling (`docs/SCORECARD_STEPS.md` R05).
"""

from __future__ import annotations

from datetime import UTC, datetime

__all__ = [
    "coerce_db_utc_datetime",
    "normalize_aware_utc_datetime",
]


def coerce_db_utc_datetime(value: datetime | None) -> datetime | None:
    """Coerces a DB-returned `datetime` (naive UTC on SQLite or aware on PG) to UTC."""
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def normalize_aware_utc_datetime(
    value: datetime | None, field_name: str
) -> datetime | None:
    """Validates an optional timezone-aware `datetime` and normalizes it to UTC."""
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise TypeError(
            f"{field_name} must be a timezone-aware datetime or None, "
            f"got {type(value).__name__}."
        )
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(
            f"{field_name} must be timezone-aware (naive datetime rejected)."
        )
    return value.astimezone(UTC)
