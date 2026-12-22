"""Add driver rankings, hard floors, rank solver config, and excused attendance schema.

Revision ID: 0004_driver_rankings_and_excused
Revises: 0003_drop_assignment_driver_fk
Create Date: 2026-12-21

Forward schema migration (D-013):
- Adds `driver_profiles.hard_min_wkly` (DEFAULT 2), backfills populated rows
  including Fill-In drivers (`min_wkly=0`) so `0 <= hard_min_wkly <= min_wkly`,
  and enforces `ck_driver_profiles_hard_min_wkly`.
- Adds rank-priority columns and non-negative check constraints to `solver_configs`.
- Adds `is_excused` and `incident_category` with PostgreSQL-safe boolean parity
  check constraints to `call_out_records` and `tardiness_records`.
- Creates 4 normalized Manager-only ranking tables (`ranking_policy_configs`,
  `ranking_metric_definitions`, `driver_ranking_values`, `driver_rank_overrides`)
  with zero cascading FKs to `driver_profiles.name` (so roster reloads preserve
  ranking stats and overrides) and case-insensitive unique index
  `uq_driver_rank_overrides_lower_name`.
- Bounds PostgreSQL DDL sessions with `SET lock_timeout = '5s'` and
  `SET statement_timeout = '30s'` and validates new CheckConstraints on existing
  tables via `NOT VALID` followed by `VALIDATE CONSTRAINT`.

Rollback note:
- `downgrade()` drops the 4 ranking tables/indexes and removes the additive
  columns and check constraints from `tardiness_records`, `call_out_records`,
  `solver_configs`, and `driver_profiles` without dropping any pre-existing tables.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004_driver_rankings_and_excused"
down_revision: str | None = "0003_drop_assignment_driver_fk"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BACKFILL_HARD_MIN_SQL = (
    "UPDATE driver_profiles "
    "SET hard_min_wkly = CASE "
    "WHEN min_wkly < 0 THEN 0 "
    "WHEN hard_min_wkly < 0 THEN 0 "
    "WHEN hard_min_wkly > min_wkly THEN min_wkly "
    "ELSE hard_min_wkly END "
    "WHERE hard_min_wkly < 0 OR hard_min_wkly > min_wkly"
)

_CALL_OUT_PARITY_CHECK = (
    "(is_excused = false AND incident_category = 'unexcused_callout') OR "
    "(is_excused = true AND incident_category IN "
    "('excused_sick', 'excused_pto', 'excused_other'))"
)

_TARDINESS_PARITY_CHECK = (
    "(is_excused = false AND incident_category = 'unexcused_tardy') OR "
    "(is_excused = true AND incident_category = 'excused_tardy')"
)


def _apply_pg_ddl_timeouts() -> None:
    """Bounds PostgreSQL DDL execution with lock and statement timeouts."""
    if op.get_context().dialect.name == "postgresql":
        op.execute(sa.text("SET lock_timeout = '5s'"))
        op.execute(sa.text("SET statement_timeout = '30s'"))


_EXPECTED_RANKING_TABLE_COLUMNS: dict[str, frozenset[str]] = {
    "ranking_policy_configs": frozenset(
        {
            "id",
            "enabled",
            "tier1_reliability_threshold",
            "tier2_floor_reliability_pct",
            "tardy_weight",
            "lookback_days",
            "min_scheduled_shifts_for_tier2",
            "legacy_review_acknowledged",
            "updated_by",
            "updated_at",
        }
    ),
    "ranking_metric_definitions": frozenset(
        {
            "metric_key",
            "display_name",
            "is_builtin",
            "is_active",
            "weight",
            "direction",
            "normalization_mode",
            "display_order",
            "created_at",
            "updated_at",
        }
    ),
    "driver_ranking_values": frozenset(
        {
            "driver_name",
            "metric_key",
            "numeric_value",
            "updated_by",
            "updated_at",
        }
    ),
    "driver_rank_overrides": frozenset(
        {
            "driver_name",
            "manual_rank",
            "override_reason",
            "updated_by",
            "updated_at",
        }
    ),
}


def _existing_tables_online() -> set[str]:
    """Returns existing table names in online mode; empty set in offline `--sql` mode."""
    if op.get_context().as_sql:
        return set()
    return set(sa.inspect(op.get_bind()).get_table_names())


def _assert_existing_ranking_table_columns_match(table_name: str) -> None:
    """Fails fast if a pre-existing ranking table is missing expected 0004 columns."""
    expected = _EXPECTED_RANKING_TABLE_COLUMNS[table_name]
    actual = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table_name)}
    missing = sorted(expected - actual)
    if missing:
        raise RuntimeError(
            f"Pre-existing table {table_name!r} is incompatible with revision {revision!r} "
            f"(missing column(s): {', '.join(missing)}). Drop or back up the legacy table "
            "before re-running `alembic upgrade head`."
        )


def _index_exists_online(table_name: str, index_name: str) -> bool:
    """Returns True if `index_name` already exists on `table_name` in online mode."""
    ctx = op.get_context()
    if ctx.as_sql:
        return False
    bind = op.get_bind()
    if ctx.dialect.name == "postgresql":
        found = bind.execute(
            sa.text(
                "SELECT 1 FROM pg_indexes "
                "WHERE schemaname = current_schema() "
                "AND tablename = :tbl AND indexname = :idx"
            ),
            {"tbl": table_name, "idx": index_name},
        ).scalar()
        return found is not None
    if ctx.dialect.name == "sqlite":
        found = bind.execute(
            sa.text(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'index' AND tbl_name = :tbl AND name = :idx"
            ),
            {"tbl": table_name, "idx": index_name},
        ).scalar()
        return found is not None
    return any(
        idx.get("name") == index_name
        for idx in sa.inspect(bind).get_indexes(table_name)
    )


def upgrade() -> None:
    """Applies the deltas-only 0004 driver ranking and excused attendance migration."""
    _apply_pg_ddl_timeouts()
    dialect_name = op.get_context().dialect.name

    # 1. driver_profiles: add hard_min_wkly, backfill <= min_wkly, then enforce CheckConstraint
    op.add_column(
        "driver_profiles",
        sa.Column(
            "hard_min_wkly",
            sa.Integer(),
            server_default=sa.text("2"),
            nullable=False,
        ),
    )
    op.execute(sa.text(_BACKFILL_HARD_MIN_SQL))

    if dialect_name == "postgresql":
        op.execute(
            sa.text(
                "ALTER TABLE driver_profiles "
                "ADD CONSTRAINT ck_driver_profiles_hard_min_wkly "
                "CHECK (hard_min_wkly >= 0 AND hard_min_wkly <= min_wkly) NOT VALID"
            )
        )
        op.execute(
            sa.text(
                "ALTER TABLE driver_profiles "
                "VALIDATE CONSTRAINT ck_driver_profiles_hard_min_wkly"
            )
        )
    else:
        with op.batch_alter_table("driver_profiles") as batch_op:
            batch_op.create_check_constraint(
                "ck_driver_profiles_hard_min_wkly",
                "hard_min_wkly >= 0 AND hard_min_wkly <= min_wkly",
            )

    # 2. solver_configs: add rank-priority toggle & penalty weights + non-neg CheckConstraints
    if dialect_name == "postgresql":
        op.add_column(
            "solver_configs",
            sa.Column(
                "use_rank_priority_mode",
                sa.Boolean(),
                server_default=sa.text("true"),
                nullable=False,
            ),
        )
        op.add_column(
            "solver_configs",
            sa.Column(
                "weight_tier2_soft_max_excess",
                sa.Integer(),
                server_default=sa.text("180000"),
                nullable=False,
            ),
        )
        op.add_column(
            "solver_configs",
            sa.Column(
                "weight_hard_floor_shortfall",
                sa.Integer(),
                server_default=sa.text("80000"),
                nullable=False,
            ),
        )
        op.add_column(
            "solver_configs",
            sa.Column(
                "weight_soft_min_shortfall",
                sa.Integer(),
                server_default=sa.text("35000"),
                nullable=False,
            ),
        )
        op.add_column(
            "solver_configs",
            sa.Column(
                "weight_rank_priority_bonus",
                sa.Integer(),
                server_default=sa.text("4000"),
                nullable=False,
            ),
        )
        op.execute(
            sa.text(
                "ALTER TABLE solver_configs "
                "ADD CONSTRAINT ck_solver_configs_tier2_soft_max_non_neg "
                "CHECK (weight_tier2_soft_max_excess >= 0) NOT VALID"
            )
        )
        op.execute(
            sa.text(
                "ALTER TABLE solver_configs "
                "VALIDATE CONSTRAINT ck_solver_configs_tier2_soft_max_non_neg"
            )
        )
        op.execute(
            sa.text(
                "ALTER TABLE solver_configs "
                "ADD CONSTRAINT ck_solver_configs_hard_floor_non_neg "
                "CHECK (weight_hard_floor_shortfall >= 0) NOT VALID"
            )
        )
        op.execute(
            sa.text(
                "ALTER TABLE solver_configs "
                "VALIDATE CONSTRAINT ck_solver_configs_hard_floor_non_neg"
            )
        )
        op.execute(
            sa.text(
                "ALTER TABLE solver_configs "
                "ADD CONSTRAINT ck_solver_configs_soft_min_non_neg "
                "CHECK (weight_soft_min_shortfall >= 0) NOT VALID"
            )
        )
        op.execute(
            sa.text(
                "ALTER TABLE solver_configs "
                "VALIDATE CONSTRAINT ck_solver_configs_soft_min_non_neg"
            )
        )
        op.execute(
            sa.text(
                "ALTER TABLE solver_configs "
                "ADD CONSTRAINT ck_solver_configs_rank_priority_non_neg "
                "CHECK (weight_rank_priority_bonus >= 0) NOT VALID"
            )
        )
        op.execute(
            sa.text(
                "ALTER TABLE solver_configs "
                "VALIDATE CONSTRAINT ck_solver_configs_rank_priority_non_neg"
            )
        )
    else:
        with op.batch_alter_table("solver_configs") as batch_op:
            batch_op.add_column(
                sa.Column(
                    "use_rank_priority_mode",
                    sa.Boolean(),
                    server_default=sa.text("true"),
                    nullable=False,
                )
            )
            batch_op.add_column(
                sa.Column(
                    "weight_tier2_soft_max_excess",
                    sa.Integer(),
                    server_default=sa.text("180000"),
                    nullable=False,
                )
            )
            batch_op.add_column(
                sa.Column(
                    "weight_hard_floor_shortfall",
                    sa.Integer(),
                    server_default=sa.text("80000"),
                    nullable=False,
                )
            )
            batch_op.add_column(
                sa.Column(
                    "weight_soft_min_shortfall",
                    sa.Integer(),
                    server_default=sa.text("35000"),
                    nullable=False,
                )
            )
            batch_op.add_column(
                sa.Column(
                    "weight_rank_priority_bonus",
                    sa.Integer(),
                    server_default=sa.text("4000"),
                    nullable=False,
                )
            )
            batch_op.create_check_constraint(
                "ck_solver_configs_tier2_soft_max_non_neg",
                "weight_tier2_soft_max_excess >= 0",
            )
            batch_op.create_check_constraint(
                "ck_solver_configs_hard_floor_non_neg",
                "weight_hard_floor_shortfall >= 0",
            )
            batch_op.create_check_constraint(
                "ck_solver_configs_soft_min_non_neg",
                "weight_soft_min_shortfall >= 0",
            )
            batch_op.create_check_constraint(
                "ck_solver_configs_rank_priority_non_neg",
                "weight_rank_priority_bonus >= 0",
            )

    # 3. call_out_records: add is_excused + incident_category + boolean parity CheckConstraint
    if dialect_name == "postgresql":
        op.add_column(
            "call_out_records",
            sa.Column(
                "is_excused",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            ),
        )
        op.add_column(
            "call_out_records",
            sa.Column(
                "incident_category",
                sa.String(length=32),
                server_default=sa.text("'unexcused_callout'"),
                nullable=False,
            ),
        )
        op.execute(
            sa.text(
                "ALTER TABLE call_out_records "
                "ADD CONSTRAINT ck_call_out_records_excused_category_parity "
                "CHECK ((is_excused = false AND incident_category = 'unexcused_callout') OR "
                "(is_excused = true AND incident_category IN "
                "('excused_sick', 'excused_pto', 'excused_other'))) NOT VALID"
            )
        )
        op.execute(
            sa.text(
                "ALTER TABLE call_out_records "
                "VALIDATE CONSTRAINT ck_call_out_records_excused_category_parity"
            )
        )
    else:
        with op.batch_alter_table("call_out_records") as batch_op:
            batch_op.add_column(
                sa.Column(
                    "is_excused",
                    sa.Boolean(),
                    server_default=sa.text("false"),
                    nullable=False,
                )
            )
            batch_op.add_column(
                sa.Column(
                    "incident_category",
                    sa.String(length=32),
                    server_default=sa.text("'unexcused_callout'"),
                    nullable=False,
                )
            )
            batch_op.create_check_constraint(
                "ck_call_out_records_excused_category_parity",
                _CALL_OUT_PARITY_CHECK,
            )

    # 4. tardiness_records: add is_excused + incident_category + boolean parity CheckConstraint
    if dialect_name == "postgresql":
        op.add_column(
            "tardiness_records",
            sa.Column(
                "is_excused",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            ),
        )
        op.add_column(
            "tardiness_records",
            sa.Column(
                "incident_category",
                sa.String(length=32),
                server_default=sa.text("'unexcused_tardy'"),
                nullable=False,
            ),
        )
        op.execute(
            sa.text(
                "ALTER TABLE tardiness_records "
                "ADD CONSTRAINT ck_tardiness_records_excused_category_parity "
                "CHECK ((is_excused = false AND incident_category = 'unexcused_tardy') OR "
                "(is_excused = true AND incident_category = 'excused_tardy')) NOT VALID"
            )
        )
        op.execute(
            sa.text(
                "ALTER TABLE tardiness_records "
                "VALIDATE CONSTRAINT ck_tardiness_records_excused_category_parity"
            )
        )
    else:
        with op.batch_alter_table("tardiness_records") as batch_op:
            batch_op.add_column(
                sa.Column(
                    "is_excused",
                    sa.Boolean(),
                    server_default=sa.text("false"),
                    nullable=False,
                )
            )
            batch_op.add_column(
                sa.Column(
                    "incident_category",
                    sa.String(length=32),
                    server_default=sa.text("'unexcused_tardy'"),
                    nullable=False,
                )
            )
            batch_op.create_check_constraint(
                "ck_tardiness_records_excused_category_parity",
                _TARDINESS_PARITY_CHECK,
            )

    # 5. Create 4 normalized ranking tables (zero cascading FK to driver_profiles.name).
    #    Skip tables/indexes already created by app startup `init_db()` (`Base.metadata.create_all`)
    #    when `streamlit run app.py` ran before `alembic upgrade head`.
    existing_tables = _existing_tables_online()

    if "ranking_policy_configs" not in existing_tables:
        op.create_table(
            "ranking_policy_configs",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column(
                "enabled",
                sa.Boolean(),
                server_default=sa.text("true"),
                nullable=False,
            ),
            sa.Column(
                "tier1_reliability_threshold",
                sa.Float(),
                server_default=sa.text("95.0"),
                nullable=False,
            ),
            sa.Column(
                "tier2_floor_reliability_pct",
                sa.Float(),
                server_default=sa.text("70.0"),
                nullable=False,
            ),
            sa.Column(
                "tardy_weight",
                sa.Float(),
                server_default=sa.text("0.5"),
                nullable=False,
            ),
            sa.Column(
                "lookback_days",
                sa.Integer(),
                server_default=sa.text("60"),
                nullable=False,
            ),
            sa.Column(
                "min_scheduled_shifts_for_tier2",
                sa.Integer(),
                server_default=sa.text("5"),
                nullable=False,
            ),
            sa.Column(
                "legacy_review_acknowledged",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            ),
            sa.Column(
                "updated_by",
                sa.String(length=128),
                server_default=sa.text("'system'"),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.CheckConstraint("id = 1", name="ck_ranking_policy_configs_singleton"),
            sa.CheckConstraint(
                "tier1_reliability_threshold >= 0.0 AND tier1_reliability_threshold <= 100.0",
                name="ck_ranking_policy_tier1_threshold_range",
            ),
            sa.CheckConstraint(
                "tier2_floor_reliability_pct >= 0.0 AND tier2_floor_reliability_pct <= 100.0",
                name="ck_ranking_policy_tier2_floor_range",
            ),
            sa.CheckConstraint(
                "tier2_floor_reliability_pct < tier1_reliability_threshold",
                name="ck_ranking_policy_tier2_below_tier1",
            ),
            sa.CheckConstraint(
                "tardy_weight >= 0.0",
                name="ck_ranking_policy_tardy_weight_non_neg",
            ),
            sa.CheckConstraint(
                "lookback_days >= 1",
                name="ck_ranking_policy_lookback_days_pos",
            ),
            sa.CheckConstraint(
                "min_scheduled_shifts_for_tier2 >= 0",
                name="ck_ranking_policy_min_shifts_non_neg",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_ranking_policy_configs"),
        )
    else:
        _assert_existing_ranking_table_columns_match("ranking_policy_configs")

    if "ranking_metric_definitions" not in existing_tables:
        op.create_table(
            "ranking_metric_definitions",
            sa.Column("metric_key", sa.String(length=64), nullable=False),
            sa.Column("display_name", sa.String(length=128), nullable=False),
            sa.Column(
                "is_builtin",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            ),
            sa.Column(
                "is_active",
                sa.Boolean(),
                server_default=sa.text("true"),
                nullable=False,
            ),
            sa.Column(
                "weight",
                sa.Float(),
                server_default=sa.text("0.0"),
                nullable=False,
            ),
            sa.Column(
                "direction",
                sa.String(length=16),
                server_default=sa.text("'higher_is_better'"),
                nullable=False,
            ),
            sa.Column(
                "normalization_mode",
                sa.String(length=24),
                server_default=sa.text("'fleet_minmax'"),
                nullable=False,
            ),
            sa.Column(
                "display_order",
                sa.Integer(),
                server_default=sa.text("0"),
                nullable=False,
            ),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.CheckConstraint(
                "weight >= 0.0", name="ck_ranking_metric_defs_weight_non_neg"
            ),
            sa.CheckConstraint(
                "direction IN ('higher_is_better', 'lower_is_better')",
                name="ck_ranking_metric_defs_direction",
            ),
            sa.CheckConstraint(
                "normalization_mode IN ('percent_0_100', 'fleet_minmax')",
                name="ck_ranking_metric_defs_norm_mode",
            ),
            sa.PrimaryKeyConstraint("metric_key", name="pk_ranking_metric_definitions"),
        )
    else:
        _assert_existing_ranking_table_columns_match("ranking_metric_definitions")
    if not _index_exists_online(
        "ranking_metric_definitions", "ix_ranking_metric_defs_order"
    ):
        op.create_index(
            "ix_ranking_metric_defs_order",
            "ranking_metric_definitions",
            ["display_order", "metric_key"],
            unique=False,
        )

    if "driver_ranking_values" not in existing_tables:
        op.create_table(
            "driver_ranking_values",
            sa.Column("driver_name", sa.String(length=64), nullable=False),
            sa.Column("metric_key", sa.String(length=64), nullable=False),
            sa.Column("numeric_value", sa.Float(), nullable=False),
            sa.Column(
                "updated_by",
                sa.String(length=128),
                server_default=sa.text("'system'"),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.ForeignKeyConstraint(
                ["metric_key"],
                ["ranking_metric_definitions.metric_key"],
                name="fk_driver_ranking_values_metric_key",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint(
                "driver_name", "metric_key", name="pk_driver_ranking_values"
            ),
        )
    else:
        _assert_existing_ranking_table_columns_match("driver_ranking_values")
    if not _index_exists_online(
        "driver_ranking_values", "ix_driver_ranking_values_driver_name"
    ):
        op.create_index(
            "ix_driver_ranking_values_driver_name",
            "driver_ranking_values",
            ["driver_name"],
            unique=False,
        )
    if not _index_exists_online(
        "driver_ranking_values", "ix_driver_ranking_values_metric_key"
    ):
        op.create_index(
            "ix_driver_ranking_values_metric_key",
            "driver_ranking_values",
            ["metric_key"],
            unique=False,
        )

    if "driver_rank_overrides" not in existing_tables:
        op.create_table(
            "driver_rank_overrides",
            sa.Column("driver_name", sa.String(length=64), nullable=False),
            sa.Column("manual_rank", sa.Integer(), nullable=False),
            sa.Column("override_reason", sa.Text(), nullable=False),
            sa.Column(
                "updated_by",
                sa.String(length=128),
                server_default=sa.text("'system'"),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.CheckConstraint(
                "manual_rank >= 1", name="ck_driver_rank_overrides_manual_rank_pos"
            ),
            sa.CheckConstraint(
                "length(trim(override_reason)) > 0",
                name="ck_driver_rank_overrides_reason_non_empty",
            ),
            sa.PrimaryKeyConstraint("driver_name", name="pk_driver_rank_overrides"),
        )
    else:
        _assert_existing_ranking_table_columns_match("driver_rank_overrides")
    if not _index_exists_online(
        "driver_rank_overrides", "uq_driver_rank_overrides_lower_name"
    ):
        op.create_index(
            "uq_driver_rank_overrides_lower_name",
            "driver_rank_overrides",
            [sa.text("lower(driver_name)")],
            unique=True,
        )


def downgrade() -> None:
    """Reverses the 0004 migration cleanly without dropping pre-existing tables."""
    _apply_pg_ddl_timeouts()
    dialect_name = op.get_context().dialect.name

    # 1. Drop 4 normalized ranking tables & their indexes in reverse dependency order
    op.drop_index(
        "uq_driver_rank_overrides_lower_name", table_name="driver_rank_overrides"
    )
    op.drop_table("driver_rank_overrides")
    op.drop_index(
        "ix_driver_ranking_values_metric_key", table_name="driver_ranking_values"
    )
    op.drop_index(
        "ix_driver_ranking_values_driver_name", table_name="driver_ranking_values"
    )
    op.drop_table("driver_ranking_values")
    op.drop_index(
        "ix_ranking_metric_defs_order", table_name="ranking_metric_definitions"
    )
    op.drop_table("ranking_metric_definitions")
    op.drop_table("ranking_policy_configs")

    # 2. Remove excused columns & parity constraint from tardiness_records
    if dialect_name == "postgresql":
        op.drop_constraint(
            "ck_tardiness_records_excused_category_parity",
            "tardiness_records",
            type_="check",
        )
        op.drop_column("tardiness_records", "incident_category")
        op.drop_column("tardiness_records", "is_excused")
    else:
        with op.batch_alter_table("tardiness_records") as batch_op:
            batch_op.drop_constraint(
                "ck_tardiness_records_excused_category_parity", type_="check"
            )
            batch_op.drop_column("incident_category")
            batch_op.drop_column("is_excused")

    # 3. Remove excused columns & parity constraint from call_out_records
    if dialect_name == "postgresql":
        op.drop_constraint(
            "ck_call_out_records_excused_category_parity",
            "call_out_records",
            type_="check",
        )
        op.drop_column("call_out_records", "incident_category")
        op.drop_column("call_out_records", "is_excused")
    else:
        with op.batch_alter_table("call_out_records") as batch_op:
            batch_op.drop_constraint(
                "ck_call_out_records_excused_category_parity", type_="check"
            )
            batch_op.drop_column("incident_category")
            batch_op.drop_column("is_excused")

    # 4. Remove rank-priority columns & CheckConstraints from solver_configs
    if dialect_name == "postgresql":
        op.drop_constraint(
            "ck_solver_configs_rank_priority_non_neg",
            "solver_configs",
            type_="check",
        )
        op.drop_constraint(
            "ck_solver_configs_soft_min_non_neg",
            "solver_configs",
            type_="check",
        )
        op.drop_constraint(
            "ck_solver_configs_hard_floor_non_neg",
            "solver_configs",
            type_="check",
        )
        op.drop_constraint(
            "ck_solver_configs_tier2_soft_max_non_neg",
            "solver_configs",
            type_="check",
        )
        op.drop_column("solver_configs", "weight_rank_priority_bonus")
        op.drop_column("solver_configs", "weight_soft_min_shortfall")
        op.drop_column("solver_configs", "weight_hard_floor_shortfall")
        op.drop_column("solver_configs", "weight_tier2_soft_max_excess")
        op.drop_column("solver_configs", "use_rank_priority_mode")
    else:
        with op.batch_alter_table("solver_configs") as batch_op:
            batch_op.drop_constraint(
                "ck_solver_configs_rank_priority_non_neg", type_="check"
            )
            batch_op.drop_constraint(
                "ck_solver_configs_soft_min_non_neg", type_="check"
            )
            batch_op.drop_constraint(
                "ck_solver_configs_hard_floor_non_neg", type_="check"
            )
            batch_op.drop_constraint(
                "ck_solver_configs_tier2_soft_max_non_neg", type_="check"
            )
            batch_op.drop_column("weight_rank_priority_bonus")
            batch_op.drop_column("weight_soft_min_shortfall")
            batch_op.drop_column("weight_hard_floor_shortfall")
            batch_op.drop_column("weight_tier2_soft_max_excess")
            batch_op.drop_column("use_rank_priority_mode")

    # 5. Remove hard_min_wkly & CheckConstraint from driver_profiles
    if dialect_name == "postgresql":
        op.drop_constraint(
            "ck_driver_profiles_hard_min_wkly",
            "driver_profiles",
            type_="check",
        )
        op.drop_column("driver_profiles", "hard_min_wkly")
    else:
        with op.batch_alter_table("driver_profiles") as batch_op:
            batch_op.drop_constraint("ck_driver_profiles_hard_min_wkly", type_="check")
            batch_op.drop_column("hard_min_wkly")
