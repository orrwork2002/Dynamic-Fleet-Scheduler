"""Drop legacy `assignment_records.driver -> driver_profiles.name` foreign key.

Revision ID: 0003_drop_assignment_driver_fk
Revises: 0002_driver_pins_lower_unique
Create Date: 2026-12-08

Forward schema migration (D-005 / Driver Removal Preservation):
- Idempotently drops any foreign key constraint on
  `assignment_records.driver -> driver_profiles.name` (both named
  `fk_assignment_records_driver` from Alembic 0001 and legacy unnamed
  `assignment_records_driver_fkey` constraints from pre-Alembic `create_all`,
  while acting as a safe no-op if the constraint was already dropped).
- Preserves `fk_assignment_records_vehicle`, `uq_assignment_day_vehicle_shift`,
  and `ix_assignment_records_driver_day` untouched.
- Bounds PostgreSQL DDL sessions with `SET lock_timeout = '5s'` and
  `SET statement_timeout = '30s'`.

Rollback note:
- `downgrade()` re-adds `fk_assignment_records_driver`
  (`FOREIGN KEY (driver) REFERENCES driver_profiles (name) ON DELETE CASCADE`)
  using `NOT VALID` followed by `VALIDATE CONSTRAINT` on PostgreSQL so table
  validation does not block concurrent reads/writes.
- If `assignment_records` contains rows for drivers already removed from
  `driver_profiles`, `downgrade()` will fail validation until those orphaned
  rows are archived or their `driver_profiles` rows are restored.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003_drop_assignment_driver_fk"
down_revision: str | None = "0002_driver_pins_lower_unique"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE_NAME = "assignment_records"
DRIVER_COLUMN = "driver"
REFERRED_TABLE = "driver_profiles"
REFERRED_COLUMN = "name"
FK_NAME = "fk_assignment_records_driver"

_SQLITE_UNNAMED_FK_NAME = f"fk_{TABLE_NAME}_{DRIVER_COLUMN}_{REFERRED_TABLE}"
_SQLITE_FK_NAMING_CONVENTION: dict[str, str] = {
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
}

_PG_DROP_DRIVER_FK_SQL = """
DO $$
DECLARE
    target_schema text := current_schema();
    rel_oid regclass;
    ref_oid regclass;
    r RECORD;
BEGIN
    IF target_schema IS NULL THEN
        RETURN;
    END IF;
    rel_oid := to_regclass(format('%I.%I', target_schema, 'assignment_records'));
    ref_oid := to_regclass(format('%I.%I', target_schema, 'driver_profiles'));
    IF rel_oid IS NULL OR ref_oid IS NULL THEN
        RETURN;
    END IF;
    FOR r IN
        SELECT DISTINCT c.conname
        FROM pg_constraint c
        JOIN pg_attribute a
          ON a.attrelid = c.conrelid
         AND a.attnum = ANY(c.conkey)
        WHERE c.conrelid = rel_oid
          AND c.contype = 'f'
          AND c.confrelid = ref_oid
          AND a.attname = 'driver'
    LOOP
        EXECUTE format(
            'ALTER TABLE %I.%I DROP CONSTRAINT IF EXISTS %I',
            target_schema,
            'assignment_records',
            r.conname
        );
    END LOOP;
END $$
"""

_PG_RESTORE_DRIVER_FK_SQL = """
DO $$
DECLARE
    target_schema text := current_schema();
    rel_oid regclass;
    ref_oid regclass;
    has_driver_fk boolean := false;
BEGIN
    IF target_schema IS NULL THEN
        RETURN;
    END IF;
    rel_oid := to_regclass(format('%I.%I', target_schema, 'assignment_records'));
    ref_oid := to_regclass(format('%I.%I', target_schema, 'driver_profiles'));
    IF rel_oid IS NULL OR ref_oid IS NULL THEN
        RETURN;
    END IF;
    SELECT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_attribute a
          ON a.attrelid = c.conrelid
         AND a.attnum = ANY(c.conkey)
        WHERE c.conrelid = rel_oid
          AND c.contype = 'f'
          AND c.confrelid = ref_oid
          AND a.attname = 'driver'
    ) INTO has_driver_fk;
    IF NOT has_driver_fk THEN
        EXECUTE format(
            'ALTER TABLE %I.%I ADD CONSTRAINT %I FOREIGN KEY (driver) REFERENCES %I.%I (name) ON DELETE CASCADE NOT VALID',
            target_schema,
            'assignment_records',
            'fk_assignment_records_driver',
            target_schema,
            'driver_profiles'
        );
        EXECUTE format(
            'ALTER TABLE %I.%I VALIDATE CONSTRAINT %I',
            target_schema,
            'assignment_records',
            'fk_assignment_records_driver'
        );
    END IF;
END $$
"""


def _apply_pg_ddl_timeouts() -> None:
    """Bounds PostgreSQL DDL execution with lock and statement timeouts."""
    if op.get_context().dialect.name == "postgresql":
        op.execute(sa.text("SET lock_timeout = '5s'"))
        op.execute(sa.text("SET statement_timeout = '30s'"))


def _get_driver_fks_online() -> list[dict[str, object]]:
    """Returns foreign key metadata dicts referencing `driver_profiles` on `assignment_records.driver`."""
    inspector = sa.inspect(op.get_bind())
    if TABLE_NAME not in set(inspector.get_table_names()):
        return []
    return [
        dict(fk)
        for fk in inspector.get_foreign_keys(TABLE_NAME)
        if fk.get("referred_table") == REFERRED_TABLE
        and DRIVER_COLUMN in (fk.get("constrained_columns") or [])
    ]


def upgrade() -> None:
    """Idempotently drops any FK from `assignment_records.driver` to `driver_profiles.name`."""
    _apply_pg_ddl_timeouts()
    ctx = op.get_context()
    if ctx.dialect.name == "postgresql":
        op.execute(sa.text(_PG_DROP_DRIVER_FK_SQL))
        return

    if ctx.as_sql:
        with op.batch_alter_table(TABLE_NAME) as batch_op:
            batch_op.drop_constraint(FK_NAME, type_="foreignkey")
        return

    driver_fks = _get_driver_fks_online()
    if not driver_fks:
        return

    has_unnamed = any(not fk.get("name") for fk in driver_fks)
    fk_names_to_drop: list[str] = []
    for fk in driver_fks:
        raw_name = fk.get("name")
        target_name = str(raw_name) if raw_name else _SQLITE_UNNAMED_FK_NAME
        if target_name not in fk_names_to_drop:
            fk_names_to_drop.append(target_name)

    if has_unnamed:
        with op.batch_alter_table(
            TABLE_NAME, naming_convention=_SQLITE_FK_NAMING_CONVENTION
        ) as batch_op:
            for fk_name in fk_names_to_drop:
                batch_op.drop_constraint(fk_name, type_="foreignkey")
    else:
        with op.batch_alter_table(TABLE_NAME) as batch_op:
            for fk_name in fk_names_to_drop:
                batch_op.drop_constraint(fk_name, type_="foreignkey")


def downgrade() -> None:
    """Restores `fk_assignment_records_driver` (`assignment_records.driver -> driver_profiles.name`)."""
    _apply_pg_ddl_timeouts()
    ctx = op.get_context()
    if ctx.dialect.name == "postgresql":
        op.execute(sa.text(_PG_RESTORE_DRIVER_FK_SQL))
        return

    if not ctx.as_sql and _get_driver_fks_online():
        return

    with op.batch_alter_table(TABLE_NAME) as batch_op:
        batch_op.create_foreign_key(
            FK_NAME,
            REFERRED_TABLE,
            [DRIVER_COLUMN],
            [REFERRED_COLUMN],
            ondelete="CASCADE",
        )
