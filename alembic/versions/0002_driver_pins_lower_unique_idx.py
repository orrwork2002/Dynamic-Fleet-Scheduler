"""Add case-insensitive unique functional index on `driver_pins.driver_name`.

Revision ID: 0002_driver_pins_lower_unique
Revises: 0001_neon_hardening_and_auth
Create Date: 2026-12-07

Forward schema migration (D-008):
- Creates unique functional index `uq_driver_pins_lower_name` on
  `driver_pins (lower(driver_name))` so concurrent registrations of case
  variants (e.g. `"Alex"` and `"alex"`) are rejected at the database layer.
- Bounds PostgreSQL DDL sessions with `SET lock_timeout = '5s'` and
  `SET statement_timeout = '30s'`.

Rollback note:
- `downgrade()` drops `uq_driver_pins_lower_name` without altering rows or
  dropping `driver_pins`.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002_driver_pins_lower_unique"
down_revision: str | None = "0001_neon_hardening_and_auth"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_NAME = "uq_driver_pins_lower_name"
TABLE_NAME = "driver_pins"


def _apply_pg_ddl_timeouts() -> None:
    """Bounds PostgreSQL DDL execution with lock and statement timeouts."""
    if op.get_context().dialect.name == "postgresql":
        op.execute(sa.text("SET lock_timeout = '5s'"))
        op.execute(sa.text("SET statement_timeout = '30s'"))


def upgrade() -> None:
    """Adds unique functional index `uq_driver_pins_lower_name` on `lower(driver_name)`."""
    _apply_pg_ddl_timeouts()
    op.create_index(
        INDEX_NAME,
        TABLE_NAME,
        [sa.text("lower(driver_name)")],
        unique=True,
    )


def downgrade() -> None:
    """Drops unique functional index `uq_driver_pins_lower_name`."""
    _apply_pg_ddl_timeouts()
    op.drop_index(INDEX_NAME, table_name=TABLE_NAME)
