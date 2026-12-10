"""Neon schema hardening, auth/email tables, and structured swap metadata.

Revision ID: 0001_neon_hardening_and_auth
Revises:
Create Date: 2026-12-06

Expand migration (D-001, D-003, D-005):
- Widens `assignment_records.shift` and `historical_grid_cells.shift` from
  `VARCHAR(16)` to `VARCHAR(32)` so `"Afternoon (Seat 2)"` persists cleanly.
- Widens `historical_grid_cells.assigned_value` from `VARCHAR(64)` to
  `VARCHAR(128)` so `"CALLED OUT: "` + 64-char driver names persist cleanly.
- Creates normalized `app_security_settings`, `driver_pins`, and
  `email_dispatch_logs` tables with explicit PK/CK/IX names.
- Adds nullable structured swap/PTO metadata columns (`request_kind`,
  `pto_day_indices`, `vacated_slots`, `submitted_by_role`) and named
  `ck_swap_requests_request_kind` (`NOT VALID` -> `VALIDATE CONSTRAINT` on
  PostgreSQL) to `swap_requests`.

Rollback note:
- `downgrade()` narrows `shift` and `assigned_value` back to their pre-0001
  widths (`VARCHAR(16)` / `VARCHAR(64)`). If widened rows longer than 16/64
  chars were inserted after upgrade, clean or archive those values before
  downgrading.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0001_neon_hardening_and_auth"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSONB_TYPE = postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), "sqlite")


def _ensure_pre_0001_baseline_tables() -> None:
    """
    Bootstraps missing pre-0001 baseline tables only when upgrading a brand-new empty
    database. Existing databases initialized via `Base.metadata.create_all()` already
    have these tables and skip straight to the expand DDL.
    """
    if op.get_context().as_sql:
        return
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())

    if "system_constraint_params" not in existing_tables:
        op.create_table(
            "system_constraint_params",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("max_shifts_per_driver_day", sa.Integer(), nullable=False),
            sa.Column("high_availability_threshold_days", sa.Integer(), nullable=False),
            sa.Column("target_band_min", sa.Integer(), nullable=False),
            sa.Column("target_band_max", sa.Integer(), nullable=False),
            sa.Column("fair_share_target_avg", sa.Integer(), nullable=False),
            sa.Column("total_driver_headcount", sa.Integer(), nullable=False),
            sa.Column("morning_drivers_headcount", sa.Integer(), nullable=False),
            sa.Column("afternoon_drivers_headcount", sa.Integer(), nullable=False),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("id", name="pk_system_constraint_params"),
        )

    if "solver_configs" not in existing_tables:
        op.create_table(
            "solver_configs",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("time_limit_seconds", sa.Float(), nullable=False),
            sa.Column("num_search_workers", sa.Integer(), nullable=False),
            sa.Column("enforce_exact_weekly_targets", sa.Boolean(), nullable=False),
            sa.Column("strict_shift_type", sa.Boolean(), nullable=False),
            sa.Column("freeze_before_day_idx", sa.Integer(), nullable=False),
            sa.Column("preserve_existing_schedule", sa.Boolean(), nullable=False),
            sa.Column("weight_2wk_variance", sa.Integer(), nullable=False),
            sa.Column("weight_weekly_split_variance", sa.Integer(), nullable=False),
            sa.Column("weight_priority_boost_bonus", sa.Integer(), nullable=False),
            sa.Column("weight_30d_equity_bonus", sa.Integer(), nullable=False),
            sa.Column("weight_preferred_vehicle", sa.Integer(), nullable=False),
            sa.Column("weight_vehicle_consistency", sa.Integer(), nullable=False),
            sa.Column("weight_consecutive_days", sa.Integer(), nullable=False),
            sa.Column("weight_reference_similarity", sa.Integer(), nullable=False),
            sa.Column("weight_day_work_change", sa.Integer(), nullable=False),
            sa.Column("weight_unaffected_vehicle_change", sa.Integer(), nullable=False),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("id", name="pk_solver_configs"),
        )

    if "cycle_date_configs" not in existing_tables:
        op.create_table(
            "cycle_date_configs",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("week1_start", sa.Date(), nullable=False),
            sa.Column("cycle_length_days", sa.Integer(), nullable=False),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("id", name="pk_cycle_date_configs"),
        )

    if "vehicle_specs" not in existing_tables:
        op.create_table(
            "vehicle_specs",
            sa.Column("vehicle_id", sa.String(length=16), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("shifts_per_day", sa.Integer(), nullable=False),
            sa.Column("display_order", sa.Integer(), nullable=False),
            sa.CheckConstraint("status IN ('Active', 'Grounded')", name="ck_vehicle_specs_status"),
            sa.CheckConstraint("shifts_per_day >= 1", name="ck_vehicle_specs_shifts_per_day"),
            sa.PrimaryKeyConstraint("vehicle_id", name="pk_vehicle_specs"),
        )

    if "vehicle_grounded_days" not in existing_tables:
        op.create_table(
            "vehicle_grounded_days",
            sa.Column("vehicle_id", sa.String(length=16), nullable=False),
            sa.Column("grounded_from_day_idx", sa.Integer(), nullable=False),
            sa.CheckConstraint(
                "grounded_from_day_idx >= 0",
                name="ck_vehicle_grounded_day_idx_non_neg",
            ),
            sa.ForeignKeyConstraint(
                ["vehicle_id"],
                ["vehicle_specs.vehicle_id"],
                name="fk_vehicle_grounded_days_vehicle_id",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("vehicle_id", name="pk_vehicle_grounded_days"),
        )

    if "driver_profiles" not in existing_tables:
        op.create_table(
            "driver_profiles",
            sa.Column("name", sa.String(length=64), nullable=False),
            sa.Column("shift_type", sa.String(length=16), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("avail_days_per_wk", sa.Integer(), nullable=False),
            sa.Column("min_wkly", sa.Integer(), nullable=False),
            sa.Column("max_wkly", sa.Integer(), nullable=False),
            sa.Column("target_2wk", sa.Integer(), nullable=False),
            sa.Column("target_w1", sa.Integer(), nullable=False),
            sa.Column("target_w2", sa.Integer(), nullable=False),
            sa.Column("require_consecutive_days", sa.Boolean(), nullable=False),
            sa.Column("min_weekend_days_off", sa.Integer(), nullable=False),
            sa.Column("max_consecutive_days", sa.Integer(), nullable=False),
            sa.Column("priority_boost", sa.Boolean(), nullable=False),
            sa.Column("previous_cycle_shifts", sa.Integer(), nullable=False),
            sa.Column("last_30_days_shifts", sa.Integer(), nullable=False),
            sa.Column("custom_notes", sa.Text(), nullable=False),
            sa.Column("roster_order", sa.Integer(), nullable=False),
            sa.CheckConstraint(
                "shift_type IN ('Morning', 'Afternoon')",
                name="ck_driver_shift_type",
            ),
            sa.CheckConstraint("status IN ('Active', 'Inactive')", name="ck_driver_status"),
            sa.PrimaryKeyConstraint("name", name="pk_driver_profiles"),
        )

    if "driver_available_weekdays" not in existing_tables:
        op.create_table(
            "driver_available_weekdays",
            sa.Column("driver_name", sa.String(length=64), nullable=False),
            sa.Column("weekday_idx", sa.Integer(), nullable=False),
            sa.CheckConstraint(
                "weekday_idx >= 0 AND weekday_idx <= 6",
                name="ck_driver_avail_weekday_range",
            ),
            sa.ForeignKeyConstraint(
                ["driver_name"],
                ["driver_profiles.name"],
                name="fk_driver_available_weekdays_driver_name",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("driver_name", "weekday_idx", name="pk_driver_available_weekdays"),
        )

    if "driver_unavailable_days" not in existing_tables:
        op.create_table(
            "driver_unavailable_days",
            sa.Column("driver_name", sa.String(length=64), nullable=False),
            sa.Column("day_idx", sa.Integer(), nullable=False),
            sa.CheckConstraint("day_idx >= 0", name="ck_driver_unavail_day_non_neg"),
            sa.ForeignKeyConstraint(
                ["driver_name"],
                ["driver_profiles.name"],
                name="fk_driver_unavailable_days_driver_name",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("driver_name", "day_idx", name="pk_driver_unavailable_days"),
        )

    if "driver_preferred_vehicles" not in existing_tables:
        op.create_table(
            "driver_preferred_vehicles",
            sa.Column("driver_name", sa.String(length=64), nullable=False),
            sa.Column("vehicle_id", sa.String(length=16), nullable=False),
            sa.Column("preference_rank", sa.Integer(), nullable=False),
            sa.ForeignKeyConstraint(
                ["driver_name"],
                ["driver_profiles.name"],
                name="fk_driver_preferred_vehicles_driver_name",
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["vehicle_id"],
                ["vehicle_specs.vehicle_id"],
                name="fk_driver_preferred_vehicles_vehicle_id",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("driver_name", "vehicle_id", name="pk_driver_preferred_vehicles"),
            sa.UniqueConstraint(
                "driver_name", "preference_rank", name="uq_driver_pref_vehicle_rank"
            ),
        )

    if "assignment_records" not in existing_tables:
        op.create_table(
            "assignment_records",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("day_idx", sa.Integer(), nullable=False),
            sa.Column("week_num", sa.Integer(), nullable=False),
            sa.Column("day_label", sa.String(length=32), nullable=False),
            sa.Column("calendar_date", sa.String(length=16), nullable=False),
            sa.Column("vehicle", sa.String(length=16), nullable=False),
            sa.Column("shift", sa.String(length=16), nullable=False),
            sa.Column("driver", sa.String(length=64), nullable=False),
            sa.ForeignKeyConstraint(
                ["vehicle"],
                ["vehicle_specs.vehicle_id"],
                name="fk_assignment_records_vehicle",
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["driver"],
                ["driver_profiles.name"],
                name="fk_assignment_records_driver",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_assignment_records"),
            sa.UniqueConstraint(
                "day_idx", "vehicle", "shift", name="uq_assignment_day_vehicle_shift"
            ),
        )
        op.create_index(
            "ix_assignment_records_driver_day",
            "assignment_records",
            ["driver", "day_idx"],
            unique=False,
        )

    if "active_schedule_metadata" not in existing_tables:
        op.create_table(
            "active_schedule_metadata",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(length=128), nullable=False),
            sa.Column("objective_value", sa.Float(), nullable=False),
            sa.Column("solve_time_seconds", sa.Float(), nullable=False),
            sa.Column("grid_lookup_serialized", _JSONB_TYPE, nullable=False),
            sa.Column("driver_lookup_serialized", _JSONB_TYPE, nullable=False),
            sa.Column(
                "saved_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("id", name="pk_active_schedule_metadata"),
        )

    if "historical_cycle_records" not in existing_tables:
        op.create_table(
            "historical_cycle_records",
            sa.Column("record_id", sa.String(length=64), nullable=False),
            sa.Column("cycle_label", sa.String(length=255), nullable=False),
            sa.Column("saved_at", sa.String(length=64), nullable=False),
            sa.Column("driver_shift_counts", _JSONB_TYPE, nullable=False),
            sa.Column("driver_targets", _JSONB_TYPE, nullable=False),
            sa.Column("grid_lookup_serialized", _JSONB_TYPE, nullable=False),
            sa.Column("notes", sa.Text(), nullable=False),
            sa.PrimaryKeyConstraint("record_id", name="pk_historical_cycle_records"),
        )
        op.create_index(
            "ix_historical_cycle_records_cycle_label",
            "historical_cycle_records",
            ["cycle_label"],
            unique=False,
        )
        op.create_index(
            "ix_historical_cycle_records_saved_at",
            "historical_cycle_records",
            ["saved_at"],
            unique=False,
        )

    if "historical_driver_stats" not in existing_tables:
        op.create_table(
            "historical_driver_stats",
            sa.Column("record_id", sa.String(length=64), nullable=False),
            sa.Column("driver_name", sa.String(length=64), nullable=False),
            sa.Column("shifts_worked", sa.Integer(), nullable=False),
            sa.Column("target_shifts", sa.Integer(), nullable=False),
            sa.ForeignKeyConstraint(
                ["record_id"],
                ["historical_cycle_records.record_id"],
                name="fk_historical_driver_stats_record_id",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("record_id", "driver_name", name="pk_historical_driver_stats"),
        )

    if "historical_grid_cells" not in existing_tables:
        op.create_table(
            "historical_grid_cells",
            sa.Column("record_id", sa.String(length=64), nullable=False),
            sa.Column("day_idx", sa.Integer(), nullable=False),
            sa.Column("vehicle_id", sa.String(length=16), nullable=False),
            sa.Column("shift", sa.String(length=16), nullable=False),
            sa.Column("assigned_value", sa.String(length=64), nullable=False),
            sa.ForeignKeyConstraint(
                ["record_id"],
                ["historical_cycle_records.record_id"],
                name="fk_historical_grid_cells_record_id",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint(
                "record_id",
                "day_idx",
                "vehicle_id",
                "shift",
                name="pk_historical_grid_cells",
            ),
        )

    if "swap_requests" not in existing_tables:
        op.create_table(
            "swap_requests",
            sa.Column("id", sa.String(length=64), nullable=False),
            sa.Column("submitted_at", sa.String(length=32), nullable=False),
            sa.Column("week_of", sa.String(length=32), nullable=False),
            sa.Column("driver1", sa.String(length=64), nullable=False),
            sa.Column("driver2", sa.String(length=64), nullable=False),
            sa.Column("driver1_day_idx", sa.Integer(), nullable=True),
            sa.Column("driver1_day", sa.String(length=64), nullable=False),
            sa.Column("driver1_shift", sa.String(length=64), nullable=False),
            sa.Column("driver1_vehicle", sa.String(length=16), nullable=False),
            sa.Column("driver2_day_idx", sa.Integer(), nullable=True),
            sa.Column("driver2_day", sa.String(length=64), nullable=False),
            sa.Column("driver2_shift", sa.String(length=64), nullable=False),
            sa.Column("driver2_vehicle", sa.String(length=16), nullable=False),
            sa.Column("open_shift_request_mode", sa.String(length=16), nullable=False),
            sa.Column("notes", sa.Text(), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.CheckConstraint(
                "status IN ('Pending', 'Approved', 'Declined')",
                name="ck_swap_requests_status",
            ),
            sa.CheckConstraint(
                "open_shift_request_mode IN ('pickup', 'swap', 'giveaway')",
                name="ck_swap_requests_open_mode",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_swap_requests"),
        )
        op.create_index(
            "ix_swap_requests_status_submitted",
            "swap_requests",
            ["status", "submitted_at"],
            unique=False,
        )
        op.create_index(
            "ix_swap_requests_week_of",
            "swap_requests",
            ["week_of"],
            unique=False,
        )

    if "call_out_records" not in existing_tables:
        op.create_table(
            "call_out_records",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("week_of", sa.String(length=32), nullable=False),
            sa.Column("day_idx", sa.Integer(), nullable=False),
            sa.Column("day_label", sa.String(length=32), nullable=False),
            sa.Column("calendar_date", sa.String(length=16), nullable=False),
            sa.Column("vehicle", sa.String(length=16), nullable=False),
            sa.Column("shift", sa.String(length=32), nullable=False),
            sa.Column("driver", sa.String(length=64), nullable=False),
            sa.Column("vacated_to_open", sa.Boolean(), nullable=False),
            sa.Column("notes", sa.Text(), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("id", name="pk_call_out_records"),
            sa.UniqueConstraint(
                "calendar_date",
                "driver",
                "vehicle",
                "shift",
                name="uq_callout_date_driver_veh_shift",
            ),
        )
        op.create_index(
            "ix_call_out_records_date_driver",
            "call_out_records",
            ["calendar_date", "driver"],
            unique=False,
        )
        op.create_index(
            "ix_call_out_records_week_of",
            "call_out_records",
            ["week_of"],
            unique=False,
        )

    if "tardiness_records" not in existing_tables:
        op.create_table(
            "tardiness_records",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("week_of", sa.String(length=32), nullable=False),
            sa.Column("day_idx", sa.Integer(), nullable=False),
            sa.Column("day_label", sa.String(length=32), nullable=False),
            sa.Column("calendar_date", sa.String(length=16), nullable=False),
            sa.Column("vehicle", sa.String(length=16), nullable=False),
            sa.Column("shift", sa.String(length=32), nullable=False),
            sa.Column("driver", sa.String(length=64), nullable=False),
            sa.Column("notes", sa.Text(), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("id", name="pk_tardiness_records"),
            sa.UniqueConstraint(
                "calendar_date",
                "driver",
                "vehicle",
                "shift",
                name="uq_tardiness_date_driver_veh_shift",
            ),
        )
        op.create_index(
            "ix_tardiness_records_date_driver",
            "tardiness_records",
            ["calendar_date", "driver"],
            unique=False,
        )
        op.create_index(
            "ix_tardiness_records_week_of",
            "tardiness_records",
            ["week_of"],
            unique=False,
        )


def upgrade() -> None:
    """Applies the 0001 expand schema migration."""
    _ensure_pre_0001_baseline_tables()
    dialect_name = op.get_context().dialect.name

    # 1. Widen shift and assigned_value columns (metadata-only on PostgreSQL)
    with op.batch_alter_table("assignment_records") as batch_op:
        batch_op.alter_column(
            "shift",
            existing_type=sa.String(length=16),
            type_=sa.String(length=32),
            existing_nullable=False,
        )

    with op.batch_alter_table("historical_grid_cells") as batch_op:
        batch_op.alter_column(
            "shift",
            existing_type=sa.String(length=16),
            type_=sa.String(length=32),
            existing_nullable=False,
        )
        batch_op.alter_column(
            "assigned_value",
            existing_type=sa.String(length=64),
            type_=sa.String(length=128),
            existing_nullable=False,
        )

    # 2. Create normalized security and append-only email dispatch tables
    op.create_table(
        "app_security_settings",
        sa.Column("id", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("passcode_hash", sa.String(length=256), nullable=False),
        sa.Column("passcode_salt", sa.String(length=128), server_default=sa.text("''"), nullable=False),
        sa.Column("passcode_version", sa.Integer(), server_default=sa.text("1"), nullable=False),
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
        sa.CheckConstraint("id = 1", name="ck_app_security_settings_singleton"),
        sa.CheckConstraint("passcode_version >= 1", name="ck_app_security_passcode_version_pos"),
        sa.PrimaryKeyConstraint("id", name="pk_app_security_settings"),
    )

    op.create_table(
        "driver_pins",
        sa.Column("driver_name", sa.String(length=64), nullable=False),
        sa.Column("pin_hash", sa.String(length=256), nullable=False),
        sa.Column("pin_salt", sa.String(length=128), server_default=sa.text("''"), nullable=False),
        sa.Column("pin_version", sa.Integer(), server_default=sa.text("1"), nullable=False),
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
        sa.Column("reset_by", sa.String(length=128), nullable=True),
        sa.CheckConstraint("pin_version >= 1", name="ck_driver_pins_version_pos"),
        sa.PrimaryKeyConstraint("driver_name", name="pk_driver_pins"),
    )

    op.create_table(
        "email_dispatch_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "category",
            sa.String(length=64),
            server_default=sa.text("'Alert'"),
            nullable=False,
        ),
        sa.Column("subject", sa.String(length=255), nullable=False),
        sa.Column("recipients", _JSONB_TYPE, nullable=False),
        sa.Column(
            "delivery_status",
            sa.String(length=32),
            server_default=sa.text("'prepared'"),
            nullable=False,
        ),
        sa.Column(
            "delivery_summary",
            sa.String(length=512),
            server_default=sa.text("''"),
            nullable=False,
        ),
        sa.Column("error_summary", sa.String(length=512), nullable=True),
        sa.Column("body_preview", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("gmail_url", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("mailto_url", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.CheckConstraint(
            "delivery_status IN ('sent', 'prepared', 'skipped', 'error')",
            name="ck_email_dispatch_logs_status",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_email_dispatch_logs"),
    )
    op.create_index(
        "ix_email_dispatch_logs_created_at",
        "email_dispatch_logs",
        ["created_at"],
        unique=False,
    )
    op.create_index(
        "ix_email_dispatch_logs_category_status",
        "email_dispatch_logs",
        ["category", "delivery_status"],
        unique=False,
    )

    # 3. Add nullable structured swap/PTO metadata columns to swap_requests
    if dialect_name == "postgresql":
        op.add_column("swap_requests", sa.Column("request_kind", sa.String(length=24), nullable=True))
        op.add_column("swap_requests", sa.Column("pto_day_indices", _JSONB_TYPE, nullable=True))
        op.add_column("swap_requests", sa.Column("vacated_slots", _JSONB_TYPE, nullable=True))
        op.add_column(
            "swap_requests", sa.Column("submitted_by_role", sa.String(length=32), nullable=True)
        )
        # Add NOT VALID first, then VALIDATE to avoid blocking concurrent writes during table scan
        op.execute(
            sa.text(
                "ALTER TABLE swap_requests "
                "ADD CONSTRAINT ck_swap_requests_request_kind "
                "CHECK (request_kind IS NULL OR request_kind IN ('swap', 'pickup', 'giveaway', 'time_off')) "
                "NOT VALID"
            )
        )
        op.execute(
            sa.text(
                "ALTER TABLE swap_requests VALIDATE CONSTRAINT ck_swap_requests_request_kind"
            )
        )
    else:
        with op.batch_alter_table("swap_requests") as batch_op:
            batch_op.add_column(sa.Column("request_kind", sa.String(length=24), nullable=True))
            batch_op.add_column(sa.Column("pto_day_indices", _JSONB_TYPE, nullable=True))
            batch_op.add_column(sa.Column("vacated_slots", _JSONB_TYPE, nullable=True))
            batch_op.add_column(sa.Column("submitted_by_role", sa.String(length=32), nullable=True))
            batch_op.create_check_constraint(
                "ck_swap_requests_request_kind",
                "request_kind IS NULL OR request_kind IN ('swap', 'pickup', 'giveaway', 'time_off')",
            )


def downgrade() -> None:
    """Reverses the 0001 expand schema migration cleanly without dropping legacy tables."""
    dialect_name = op.get_context().dialect.name

    # 1. Remove structured swap/PTO metadata columns and constraint from swap_requests
    if dialect_name == "postgresql":
        op.drop_constraint("ck_swap_requests_request_kind", "swap_requests", type_="check")
        op.drop_column("swap_requests", "submitted_by_role")
        op.drop_column("swap_requests", "vacated_slots")
        op.drop_column("swap_requests", "pto_day_indices")
        op.drop_column("swap_requests", "request_kind")
    else:
        with op.batch_alter_table("swap_requests") as batch_op:
            batch_op.drop_constraint("ck_swap_requests_request_kind", type_="check")
            batch_op.drop_column("submitted_by_role")
            batch_op.drop_column("vacated_slots")
            batch_op.drop_column("pto_day_indices")
            batch_op.drop_column("request_kind")

    # 2. Drop new normalized tables and indexes
    op.drop_index("ix_email_dispatch_logs_category_status", table_name="email_dispatch_logs")
    op.drop_index("ix_email_dispatch_logs_created_at", table_name="email_dispatch_logs")
    op.drop_table("email_dispatch_logs")
    op.drop_table("driver_pins")
    op.drop_table("app_security_settings")

    # 3. Restore legacy shift and assigned_value column widths
    with op.batch_alter_table("historical_grid_cells") as batch_op:
        batch_op.alter_column(
            "assigned_value",
            existing_type=sa.String(length=128),
            type_=sa.String(length=64),
            existing_nullable=False,
        )
        batch_op.alter_column(
            "shift",
            existing_type=sa.String(length=32),
            type_=sa.String(length=16),
            existing_nullable=False,
        )

    with op.batch_alter_table("assignment_records") as batch_op:
        batch_op.alter_column(
            "shift",
            existing_type=sa.String(length=32),
            type_=sa.String(length=16),
            existing_nullable=False,
        )
