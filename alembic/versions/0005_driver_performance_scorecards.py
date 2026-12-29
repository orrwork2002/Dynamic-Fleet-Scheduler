"""Add driver performance scorecards schema expansion and 12 normalized tables.

Revision ID: 0005_driver_scorecards
Revises: 0004_driver_rankings_and_excused
Create Date: 2026-12-24

Forward schema migration (D-014a-i):
- Adds 12 scorecard policy/clock/weight columns and 9 named CheckConstraints
  (via phased `NOT VALID` -> `VALIDATE CONSTRAINT` on PostgreSQL) to
  `ranking_policy_configs`.
- Adds nullable `scheduled_start_time`, `cancelled_at`, `notice_minutes` and
  `ck_call_out_records_notice_minutes_non_neg` to `call_out_records`.
- Adds nullable `scheduled_start_time`, `actual_arrival_time`, `minutes_late`
  and `ck_tardiness_records_minutes_late_non_neg` to `tardiness_records`.
- Creates 12 normalized Manager-only performance scorecard tables with explicit
  `pk_`, `fk_`, `uq_`, `ck_`, and `ix_`/`uq_` objects, PostgreSQL `JSONB`
  (SQLite `JSON` variant), 3 partial unique indexes, zero FKs to
  `driver_profiles`, and zero `ON DELETE CASCADE` FKs.
- Bounds PostgreSQL DDL sessions with `SET lock_timeout = '5s'` and
  `SET statement_timeout = '30s'`.
- In online mode, validates shape (columns, nullability, server defaults, PK,
  UQs, FKs, CKs, and indexes) before skipping any pre-created 0005 object and
  fails fast with `RuntimeError` on any incompatible lookalike.

Rollback note:
- `downgrade()` drops the 12 new tables and their indexes in strict
  dependency-reversed order and removes ONLY the 0005 additive columns and
  CheckConstraints from `tardiness_records`, `call_out_records`, and
  `ranking_policy_configs`, leaving all 0004 tables, rows, checks, and indexes
  intact. Always take a verified backup before downgrading a shared database,
  as dropping 0005 tables discards feature data.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from typing import NamedTuple

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0005_driver_scorecards"
down_revision: str | None = "0004_driver_rankings_and_excused"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSONB_TYPE = postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), "sqlite")

_PG_TYPE_CAST_RE = re.compile(r"::[a-zA-Z0-9_ ]+$")


class _ColSpec(NamedTuple):
    name: str
    nullable: bool
    default: str | None = None


class _FkSpec(NamedTuple):
    constrained_columns: tuple[str, ...]
    referred_table: str
    referred_columns: tuple[str, ...]
    ondelete: str


class _TableSpec(NamedTuple):
    pk_name: str
    pk_columns: tuple[str, ...]
    columns: tuple[_ColSpec, ...]
    unique_constraints: tuple[tuple[str, tuple[str, ...]], ...] = ()
    foreign_keys: tuple[_FkSpec, ...] = ()
    check_names: tuple[str, ...] = ()


_RANKING_POLICY_0005_COL_SPECS: tuple[_ColSpec, ...] = (
    _ColSpec("use_scorecard_ranking_inputs", False, "false"),
    _ColSpec("driving_target_minutes", False, "390"),
    _ColSpec("min_performance_shifts", False, "5"),
    _ColSpec("morning_shift_start_time", False, "06:00:00"),
    _ColSpec("afternoon_shift_start_time", False, "14:30:00"),
    _ColSpec("shift_midpoint_cutoff_time", False, "12:00:00"),
    _ColSpec("short_shift_display_minutes", False, "360"),
    _ColSpec("scorecard_drive_weight", False, "dec:50.0000"),
    _ColSpec("scorecard_on_time_weight", False, "dec:30.0000"),
    _ColSpec("scorecard_speed_weight", False, "dec:20.0000"),
    _ColSpec("scorecard_target_weight", False, "dec:0.0000"),
    _ColSpec("scorecard_incomplete_weight", False, "dec:0.0000"),
)

_RANKING_POLICY_0005_CHECKS: tuple[tuple[str, str], ...] = (
    ("ck_ranking_policy_driving_target_pos", "driving_target_minutes > 0"),
    ("ck_ranking_policy_min_perf_shifts_pos", "min_performance_shifts > 0"),
    (
        "ck_ranking_policy_short_shift_display_pos",
        "short_shift_display_minutes > 0",
    ),
    (
        "ck_ranking_policy_shift_clock_order",
        (
            "morning_shift_start_time < shift_midpoint_cutoff_time "
            "AND shift_midpoint_cutoff_time < afternoon_shift_start_time"
        ),
    ),
    ("ck_ranking_policy_sc_drive_w_non_neg", "scorecard_drive_weight >= 0"),
    ("ck_ranking_policy_sc_on_time_w_non_neg", "scorecard_on_time_weight >= 0"),
    ("ck_ranking_policy_sc_speed_w_non_neg", "scorecard_speed_weight >= 0"),
    ("ck_ranking_policy_sc_target_w_non_neg", "scorecard_target_weight >= 0"),
    ("ck_ranking_policy_sc_incomp_w_non_neg", "scorecard_incomplete_weight >= 0"),
)

_CALL_OUT_0005_COL_SPECS: tuple[_ColSpec, ...] = (
    _ColSpec("scheduled_start_time", True, None),
    _ColSpec("cancelled_at", True, None),
    _ColSpec("notice_minutes", True, None),
)

_CALL_OUT_0005_CHECKS: tuple[tuple[str, str], ...] = (
    (
        "ck_call_out_records_notice_minutes_non_neg",
        "notice_minutes IS NULL OR notice_minutes >= 0",
    ),
)

_TARDINESS_0005_COL_SPECS: tuple[_ColSpec, ...] = (
    _ColSpec("scheduled_start_time", True, None),
    _ColSpec("actual_arrival_time", True, None),
    _ColSpec("minutes_late", True, None),
)

_TARDINESS_0005_CHECKS: tuple[tuple[str, str], ...] = (
    (
        "ck_tardiness_records_minutes_late_non_neg",
        "minutes_late IS NULL OR minutes_late >= 0",
    ),
)

_EXPECTED_0005_TABLES: dict[str, _TableSpec] = {
    "samsara_import_batches": _TableSpec(
        pk_name="pk_samsara_import_batches",
        pk_columns=("id",),
        columns=(
            _ColSpec("id", False, None),
            _ColSpec("status", False, "preview"),
            _ColSpec("window_start_date", False, None),
            _ColSpec("window_end_date", False, None),
            _ColSpec("source_basenames_json", False, "[]"),
            _ColSpec("file_sha256_hashes_json", False, "{}"),
            _ColSpec("content_set_digest", False, None),
            _ColSpec("reconciliation_json", False, "{}"),
            _ColSpec("inserted_shift_count", False, "0"),
            _ColSpec("updated_shift_count", False, "0"),
            _ColSpec("unchanged_shift_count", False, "0"),
            _ColSpec("skipped_shift_count", False, "0"),
            _ColSpec("preview_digest", False, None),
            _ColSpec("yellow_acknowledgements_json", False, "{}"),
            _ColSpec("actor", False, None),
            _ColSpec("created_at", False, "now"),
            _ColSpec("committed_at", True, None),
            _ColSpec("rolled_back_at", True, None),
            _ColSpec("rolled_back_by", True, None),
            _ColSpec("version", False, "1"),
        ),
        check_names=(
            "ck_samsara_import_batches_status",
            "ck_samsara_import_batches_window_order",
            "ck_samsara_import_batches_ins_cnt_non_neg",
            "ck_samsara_import_batches_upd_cnt_non_neg",
            "ck_samsara_import_batches_unch_cnt_non_neg",
            "ck_samsara_import_batches_skip_cnt_non_neg",
            "ck_samsara_import_batches_version_pos",
        ),
    ),
    "performance_archived_drivers": _TableSpec(
        pk_name="pk_performance_archived_drivers",
        pk_columns=("id",),
        columns=(
            _ColSpec("id", False, None),
            _ColSpec("display_label", False, None),
            _ColSpec("normalized_label", False, None),
            _ColSpec("samsara_driver_id", True, None),
            _ColSpec("created_by", False, None),
            _ColSpec("created_at", False, "now"),
            _ColSpec("updated_at", False, "now"),
        ),
        check_names=(
            "ck_perf_archived_drivers_label_non_empty",
            "ck_perf_archived_drivers_norm_non_empty",
        ),
    ),
    "samsara_driver_mappings": _TableSpec(
        pk_name="pk_samsara_driver_mappings",
        pk_columns=("id",),
        columns=(
            _ColSpec("id", False, None),
            _ColSpec("source_key", False, None),
            _ColSpec("source_label", False, None),
            _ColSpec("samsara_driver_id", True, None),
            _ColSpec("scheduler_driver_name", True, None),
            _ColSpec("archived_driver_id", True, None),
            _ColSpec("actor", False, None),
            _ColSpec("created_at", False, "now"),
            _ColSpec("updated_at", False, "now"),
            _ColSpec("version", False, "1"),
        ),
        unique_constraints=(
            ("uq_samsara_driver_mappings_source_key", ("source_key",)),
        ),
        foreign_keys=(
            _FkSpec(
                ("archived_driver_id",),
                "performance_archived_drivers",
                ("id",),
                "RESTRICT",
            ),
        ),
        check_names=(
            "ck_samsara_driver_mappings_src_key_non_empty",
            "ck_samsara_driver_mappings_exactly_one_target",
            "ck_samsara_driver_mappings_version_pos",
        ),
    ),
    "samsara_shift_records": _TableSpec(
        pk_name="pk_samsara_shift_records",
        pk_columns=("id",),
        columns=(
            _ColSpec("id", False, None),
            _ColSpec("canonical_driver_key", False, None),
            _ColSpec("shift_date", False, None),
            _ColSpec("on_duty_start_at", True, None),
            _ColSpec("first_drive_departure_at", True, None),
            _ColSpec("last_drive_return_at", True, None),
            _ColSpec("off_duty_at", True, None),
            _ColSpec("driving_seconds", False, None),
            _ColSpec("break_seconds", False, "0"),
            _ColSpec("speeding_seconds", False, "0"),
            _ColSpec("on_duty_seconds", True, None),
            _ColSpec("speed_tracked_seconds", True, None),
            _ColSpec("displayed_speeding_pct", True, None),
            _ColSpec("duty_record_incomplete", False, "false"),
            _ColSpec("quality_codes_json", False, "[]"),
            _ColSpec("data_notes_sanitized", True, None),
            _ColSpec("samsara_shift_id", True, None),
            _ColSpec("natural_shift_key", False, None),
            _ColSpec("source_import_batch_id", False, None),
            _ColSpec("last_updated_batch_id", False, None),
            _ColSpec("version", False, "1"),
            _ColSpec("created_at", False, "now"),
            _ColSpec("updated_at", False, "now"),
        ),
        unique_constraints=(
            ("uq_samsara_shift_records_natural_key", ("natural_shift_key",)),
        ),
        foreign_keys=(
            _FkSpec(
                ("source_import_batch_id",),
                "samsara_import_batches",
                ("id",),
                "RESTRICT",
            ),
            _FkSpec(
                ("last_updated_batch_id",),
                "samsara_import_batches",
                ("id",),
                "RESTRICT",
            ),
        ),
        check_names=(
            "ck_samsara_shift_records_drive_non_neg",
            "ck_samsara_shift_records_break_non_neg",
            "ck_samsara_shift_records_speed_non_neg",
            "ck_samsara_shift_records_duty_non_neg",
            "ck_samsara_shift_records_tracked_non_neg",
            "ck_samsara_shift_records_speed_lte_tracked",
            "ck_samsara_shift_records_disp_pct_range",
            "ck_samsara_shift_records_version_pos",
        ),
    ),
    "samsara_shift_revisions": _TableSpec(
        pk_name="pk_samsara_shift_revisions",
        pk_columns=("id",),
        columns=(
            _ColSpec("id", False, None),
            _ColSpec("batch_id", False, None),
            _ColSpec("logical_shift_key", False, None),
            _ColSpec("sequence_no", False, None),
            _ColSpec("operation", False, None),
            _ColSpec("before_json", True, None),
            _ColSpec("after_json", False, None),
            _ColSpec("resulting_version", False, None),
            _ColSpec("created_at", False, "now"),
        ),
        unique_constraints=(
            (
                "uq_samsara_shift_revisions_batch_key_seq",
                ("batch_id", "logical_shift_key", "sequence_no"),
            ),
        ),
        foreign_keys=(
            _FkSpec(
                ("batch_id",),
                "samsara_import_batches",
                ("id",),
                "RESTRICT",
            ),
        ),
        check_names=(
            "ck_samsara_shift_revisions_seq_pos",
            "ck_samsara_shift_revisions_operation",
            "ck_samsara_shift_revisions_version_pos",
        ),
    ),
    "samsara_driver_summaries": _TableSpec(
        pk_name="pk_samsara_driver_summaries",
        pk_columns=("id",),
        columns=(
            _ColSpec("id", False, None),
            _ColSpec("batch_id", False, None),
            _ColSpec("source_identity_key", False, None),
            _ColSpec("source_driver_name", False, None),
            _ColSpec("resolved_driver_key", True, None),
            _ColSpec("driver_status", False, None),
            _ColSpec("window_start_date", False, None),
            _ColSpec("window_end_date", False, None),
            _ColSpec("total_shifts_worked", False, "0"),
            _ColSpec("total_drive_seconds", False, "0"),
            _ColSpec("avg_drive_seconds", True, None),
            _ColSpec("avg_on_duty_seconds", True, None),
            _ColSpec("avg_break_seconds", True, None),
            _ColSpec("total_speeding_seconds", True, None),
            _ColSpec("pooled_speeding_pct", True, None),
            _ColSpec("speeding_pct_precision", False, "2"),
            _ColSpec("shifts_gte_6h", True, None),
            _ColSpec("pct_meeting_6h30_target", True, None),
            _ColSpec("shifts_lt_6h", True, None),
            _ColSpec("shifts_lt_4h", True, None),
            _ColSpec("validation_result", False, "unvalidated"),
            _ColSpec("covered_row_fingerprint", True, None),
            _ColSpec("raw_summary_json", False, "{}"),
            _ColSpec("created_at", False, "now"),
        ),
        unique_constraints=(
            (
                "uq_samsara_driver_summaries_batch_src",
                ("batch_id", "source_identity_key"),
            ),
        ),
        foreign_keys=(
            _FkSpec(
                ("batch_id",),
                "samsara_import_batches",
                ("id",),
                "RESTRICT",
            ),
        ),
        check_names=(
            "ck_samsara_driver_summaries_window_order",
            "ck_samsara_driver_summaries_shifts_non_neg",
            "ck_samsara_driver_summaries_drive_non_neg",
            "ck_samsara_driver_summaries_avg_drv_non_neg",
            "ck_samsara_driver_summaries_avg_duty_non_neg",
            "ck_samsara_driver_summaries_avg_brk_non_neg",
            "ck_samsara_driver_summaries_spd_non_neg",
            "ck_samsara_driver_summaries_spd_pct_range",
            "ck_samsara_driver_summaries_spd_prec_range",
            "ck_samsara_driver_summaries_gte6h_non_neg",
            "ck_samsara_driver_summaries_pct630_range",
            "ck_samsara_driver_summaries_lt6h_non_neg",
            "ck_samsara_driver_summaries_lt4h_non_neg",
            "ck_samsara_driver_summaries_val_result",
        ),
    ),
    "samsara_hub_summaries": _TableSpec(
        pk_name="pk_samsara_hub_summaries",
        pk_columns=("id",),
        columns=(
            _ColSpec("id", False, None),
            _ColSpec("batch_id", False, None),
            _ColSpec("metric_name", False, None),
            _ColSpec("value_text", False, None),
            _ColSpec("numeric_value", True, None),
            _ColSpec("unit", False, ""),
            _ColSpec("basis_note", False, ""),
            _ColSpec("validation_delta_json", True, None),
            _ColSpec("created_at", False, "now"),
        ),
        unique_constraints=(
            ("uq_samsara_hub_summaries_batch_metric", ("batch_id", "metric_name")),
        ),
        foreign_keys=(
            _FkSpec(
                ("batch_id",),
                "samsara_import_batches",
                ("id",),
                "RESTRICT",
            ),
        ),
        check_names=("ck_samsara_hub_summaries_metric_non_empty",),
    ),
    "performance_exceptions": _TableSpec(
        pk_name="pk_performance_exceptions",
        pk_columns=("id",),
        columns=(
            _ColSpec("id", False, None),
            _ColSpec("canonical_driver_key", False, None),
            _ColSpec("shift_date", False, None),
            _ColSpec("schedule_calendar_date", True, None),
            _ColSpec("schedule_vehicle", True, None),
            _ColSpec("schedule_shift_key", True, None),
            _ColSpec("samsara_shift_record_id", True, None),
            _ColSpec("logical_shift_key", True, None),
            _ColSpec("occurred_at", True, None),
            _ColSpec("duration_minutes", True, None),
            _ColSpec("category", False, None),
            _ColSpec("custom_reason", True, None),
            _ColSpec("notes", False, ""),
            _ColSpec("is_excused", False, "false"),
            _ColSpec("exclude_from_attendance", False, "false"),
            _ColSpec("exclude_from_punctuality", False, "false"),
            _ColSpec("exclude_from_drive_time", False, "false"),
            _ColSpec("exclude_from_target_rate", False, "false"),
            _ColSpec("exclude_from_incomplete_rate", False, "false"),
            _ColSpec("is_active", False, "true"),
            _ColSpec("version", False, "1"),
            _ColSpec("created_by", False, None),
            _ColSpec("updated_by", False, None),
            _ColSpec("created_at", False, "now"),
            _ColSpec("updated_at", False, "now"),
        ),
        foreign_keys=(
            _FkSpec(
                ("samsara_shift_record_id",),
                "samsara_shift_records",
                ("id",),
                "SET NULL",
            ),
        ),
        check_names=(
            "ck_perf_exceptions_duration_non_neg",
            "ck_perf_exceptions_category",
            "ck_perf_exceptions_other_custom_reason",
            "ck_perf_exceptions_version_pos",
        ),
    ),
    "performance_exception_audit_logs": _TableSpec(
        pk_name="pk_performance_exception_audit_logs",
        pk_columns=("id",),
        columns=(
            _ColSpec("id", False, None),
            _ColSpec("exception_id", False, None),
            _ColSpec("actor", False, None),
            _ColSpec("action", False, None),
            _ColSpec("before_json", True, None),
            _ColSpec("after_json", False, None),
            _ColSpec("created_at", False, "now"),
        ),
        foreign_keys=(
            _FkSpec(
                ("exception_id",),
                "performance_exceptions",
                ("id",),
                "RESTRICT",
            ),
        ),
        check_names=("ck_perf_exc_audit_logs_action",),
    ),
    "driver_coaching_records": _TableSpec(
        pk_name="pk_driver_coaching_records",
        pk_columns=("id",),
        columns=(
            _ColSpec("id", False, None),
            _ColSpec("canonical_driver_key", False, None),
            _ColSpec("coaching_date", False, None),
            _ColSpec("agreed_objectives", False, None),
            _ColSpec("manager_notes", False, ""),
            _ColSpec("follow_up_date", True, None),
            _ColSpec("completion_status", False, "Open"),
            _ColSpec("created_by", False, None),
            _ColSpec("updated_by", False, None),
            _ColSpec("created_at", False, "now"),
            _ColSpec("updated_at", False, "now"),
            _ColSpec("version", False, "1"),
        ),
        check_names=(
            "ck_driver_coaching_objectives_non_empty",
            "ck_driver_coaching_followup_gte_date",
            "ck_driver_coaching_status",
            "ck_driver_coaching_version_pos",
        ),
    ),
    "performance_review_snapshots": _TableSpec(
        pk_name="pk_performance_review_snapshots",
        pk_columns=("id",),
        columns=(
            _ColSpec("id", False, None),
            _ColSpec("canonical_driver_key", False, None),
            _ColSpec("as_of_date", False, None),
            _ColSpec("window_start_date", False, None),
            _ColSpec("window_end_date", False, None),
            _ColSpec("actor", False, None),
            _ColSpec("snapshot_payload_json", False, None),
            _ColSpec("coaching_record_id", True, None),
            _ColSpec("created_at", False, "now"),
        ),
        foreign_keys=(
            _FkSpec(
                ("coaching_record_id",),
                "driver_coaching_records",
                ("id",),
                "SET NULL",
            ),
        ),
        check_names=("ck_perf_review_snapshots_window_order",),
    ),
    "ranking_snapshots": _TableSpec(
        pk_name="pk_ranking_snapshots",
        pk_columns=("id",),
        columns=(
            _ColSpec("id", False, None),
            _ColSpec("event_id", False, None),
            _ColSpec("cause", False, None),
            _ColSpec("import_batch_id", True, None),
            _ColSpec("actor", False, None),
            _ColSpec("created_at", False, "now"),
            _ColSpec("window_start_date", False, None),
            _ColSpec("window_end_date", False, None),
            _ColSpec("ranking_mode", False, None),
            _ColSpec("policy_json", False, None),
            _ColSpec("weights_json", False, None),
            _ColSpec("input_summary_json", False, None),
            _ColSpec("driver_entries_json", False, None),
        ),
        unique_constraints=(("uq_ranking_snapshots_event_id", ("event_id",)),),
        foreign_keys=(
            _FkSpec(
                ("import_batch_id",),
                "samsara_import_batches",
                ("id",),
                "SET NULL",
            ),
        ),
        check_names=(
            "ck_ranking_snapshots_window_order",
            "ck_ranking_snapshots_mode",
        ),
    ),
}


def _apply_pg_ddl_timeouts() -> None:
    """Bounds PostgreSQL DDL execution with lock and statement timeouts."""
    if op.get_context().dialect.name == "postgresql":
        op.execute(sa.text("SET lock_timeout = '5s'"))
        op.execute(sa.text("SET statement_timeout = '30s'"))


def _existing_tables_online() -> set[str]:
    """Returns existing table names in online mode; empty set in offline `--sql` mode."""
    if op.get_context().as_sql:
        return set()
    return set(sa.inspect(op.get_bind()).get_table_names())


def _default_matches(
    actual_raw: object, expected_default: str | None, *, is_pk_id: bool = False
) -> bool:
    """Compares SQLite/PostgreSQL reflected column default against an expected normalized value."""
    raw_str = None if actual_raw is None else str(actual_raw).strip()
    if expected_default is None:
        if raw_str is None:
            return True
        return bool(is_pk_id and raw_str.lower().startswith("nextval("))

    if raw_str is None:
        return False

    cleaned = _PG_TYPE_CAST_RE.sub("", raw_str).strip()
    cleaned_lower = cleaned.lower()

    if expected_default == "now":
        return "now()" in cleaned_lower or "current_timestamp" in cleaned_lower

    if expected_default == "false":
        return cleaned_lower in ("false", "'false'", "0")
    if expected_default == "true":
        return cleaned_lower in ("true", "'true'", "1")

    unquoted = (
        cleaned[1:-1]
        if len(cleaned) >= 2 and cleaned[0] == "'" and cleaned[-1] == "'"
        else cleaned
    )

    if expected_default.startswith("dec:"):
        try:
            return Decimal(unquoted) == Decimal(expected_default[4:])
        except InvalidOperation:
            return False

    return unquoted == expected_default


def _assert_existing_table_compatible_online(table_name: str) -> None:
    """Validates a pre-created 0005 table against the exact 0005 schema contract."""
    spec = _EXPECTED_0005_TABLES[table_name]
    bind = op.get_bind()
    insp = sa.inspect(bind)

    actual_cols = {c["name"]: c for c in insp.get_columns(table_name)}
    expected_col_names = {c.name for c in spec.columns}
    missing_cols = sorted(expected_col_names - set(actual_cols))
    extra_cols = sorted(set(actual_cols) - expected_col_names)
    if missing_cols or extra_cols:
        raise RuntimeError(
            f"Pre-existing table {table_name!r} is incompatible with revision {revision!r} "
            f"(missing column(s): {missing_cols}; unexpected column(s): {extra_cols}). "
            "Drop or back up the lookalike table before re-running `alembic upgrade head`."
        )

    for col_spec in spec.columns:
        actual_col = actual_cols[col_spec.name]
        if bool(actual_col["nullable"]) is not col_spec.nullable:
            raise RuntimeError(
                f"Pre-existing table {table_name!r} column {col_spec.name!r} has "
                f"nullable={bool(actual_col['nullable'])}, expected {col_spec.nullable} "
                f"for revision {revision!r}."
            )
        if not _default_matches(
            actual_col.get("default"),
            col_spec.default,
            is_pk_id=(col_spec.name == "id"),
        ):
            raise RuntimeError(
                f"Pre-existing table {table_name!r} column {col_spec.name!r} has "
                f"incompatible server default {actual_col.get('default')!r} "
                f"(expected {col_spec.default!r}) for revision {revision!r}."
            )

    pk_info = insp.get_pk_constraint(table_name)
    if tuple(pk_info.get("constrained_columns") or ()) != spec.pk_columns:
        raise RuntimeError(
            f"Pre-existing table {table_name!r} has incompatible primary key "
            f"{pk_info!r} (expected columns {spec.pk_columns}) for revision {revision!r}."
        )
    if pk_info.get("name") and pk_info.get("name") != spec.pk_name:
        raise RuntimeError(
            f"Pre-existing table {table_name!r} has PK name {pk_info.get('name')!r}, "
            f"expected {spec.pk_name!r} for revision {revision!r}."
        )

    actual_uqs = {
        uq["name"]: tuple(uq["column_names"])
        for uq in insp.get_unique_constraints(table_name)
        if uq.get("name")
    }
    for uq_name, uq_cols in spec.unique_constraints:
        if actual_uqs.get(uq_name) != uq_cols:
            raise RuntimeError(
                f"Pre-existing table {table_name!r} is missing or has incompatible "
                f"unique constraint {uq_name!r} on {uq_cols!r} (found {actual_uqs!r})."
            )

    actual_fks = insp.get_foreign_keys(table_name)
    for fk in actual_fks:
        if fk["referred_table"] == "driver_profiles":
            raise RuntimeError(
                f"Pre-existing table {table_name!r} has forbidden FK to 'driver_profiles'."
            )
        if str((fk.get("options") or {}).get("ondelete") or "").upper() == "CASCADE":
            raise RuntimeError(
                f"Pre-existing table {table_name!r} has forbidden ON DELETE CASCADE FK."
            )
    actual_fk_sigs = {
        (
            tuple(fk["constrained_columns"]),
            fk["referred_table"],
            tuple(fk["referred_columns"]),
            str((fk.get("options") or {}).get("ondelete") or "").upper(),
        )
        for fk in actual_fks
    }
    for fk_spec in spec.foreign_keys:
        sig = (
            fk_spec.constrained_columns,
            fk_spec.referred_table,
            fk_spec.referred_columns,
            fk_spec.ondelete.upper(),
        )
        if sig not in actual_fk_sigs:
            raise RuntimeError(
                f"Pre-existing table {table_name!r} is missing expected FK {sig!r} "
                f"(found {sorted(actual_fk_sigs)!r})."
            )

    actual_cks = {
        ck["name"] for ck in insp.get_check_constraints(table_name) if ck.get("name")
    }
    missing_cks = sorted(set(spec.check_names) - actual_cks)
    if missing_cks:
        raise RuntimeError(
            f"Pre-existing table {table_name!r} is missing required CheckConstraint(s) "
            f"{missing_cks!r} for revision {revision!r}."
        )


def _get_existing_index_info_online(
    table_name: str, index_name: str
) -> tuple[bool, tuple[str, ...], str] | None:
    """Returns `(unique, column_names, definition_sql)` if index exists online, else None."""
    ctx = op.get_context()
    if ctx.as_sql:
        return None
    bind = op.get_bind()
    insp = sa.inspect(bind)
    reflected = {
        idx["name"]: idx for idx in insp.get_indexes(table_name) if idx.get("name")
    }
    raw_sql: str | None = None
    if ctx.dialect.name == "postgresql":
        row = bind.execute(
            sa.text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE schemaname = current_schema() "
                "AND tablename = :tbl AND indexname = :idx"
            ),
            {"tbl": table_name, "idx": index_name},
        ).scalar()
        if row is None:
            return None
        raw_sql = str(row)
    elif ctx.dialect.name == "sqlite":
        row = bind.execute(
            sa.text(
                "SELECT sql FROM sqlite_master "
                "WHERE type = 'index' AND tbl_name = :tbl AND name = :idx"
            ),
            {"tbl": table_name, "idx": index_name},
        ).scalar()
        if row is None:
            return None
        raw_sql = str(row)
    else:
        if index_name not in reflected:
            return None
        raw_sql = ""

    idx_meta = reflected.get(index_name)
    if idx_meta is not None:
        return (
            bool(idx_meta.get("unique")),
            tuple(str(c) for c in (idx_meta.get("column_names") or [])),
            raw_sql,
        )
    return ("UNIQUE INDEX" in raw_sql.upper(), (), raw_sql)


def _ensure_index(
    index_name: str,
    table_name: str,
    columns: Sequence[str],
    *,
    unique: bool = False,
    where_sql: str | None = None,
) -> None:
    """Creates an index, validating compatibility if it already exists in online mode."""
    existing = _get_existing_index_info_online(table_name, index_name)
    if existing is not None:
        act_unique, act_cols, act_sql = existing
        if act_unique is not unique:
            raise RuntimeError(
                f"Pre-existing index {index_name!r} on {table_name!r} has "
                f"unique={act_unique}, expected unique={unique}."
            )
        if act_cols and act_cols != tuple(columns):
            raise RuntimeError(
                f"Pre-existing index {index_name!r} on {table_name!r} covers "
                f"{act_cols!r}, expected {tuple(columns)!r}."
            )
        if where_sql is not None and "WHERE" not in act_sql.upper():
            raise RuntimeError(
                f"Pre-existing index {index_name!r} on {table_name!r} is missing "
                f"required partial predicate WHERE {where_sql!r}."
            )
        return

    if where_sql is not None:
        op.create_index(
            index_name,
            table_name,
            list(columns),
            unique=unique,
            sqlite_where=sa.text(where_sql),
            postgresql_where=sa.text(where_sql),
        )
    else:
        op.create_index(index_name, table_name, list(columns), unique=unique)


def _filter_missing_existing_table_deltas(
    table_name: str,
    col_specs: Sequence[_ColSpec],
    check_specs: Sequence[tuple[str, str]],
) -> tuple[set[str], set[str]]:
    """
    In offline `--sql` mode returns all columns/checks to add.
    In online mode inspects `table_name`, validates any pre-existing additive column
    (failing fast with `RuntimeError` on mismatch), and returns sets of still-missing
    column names and CheckConstraint names.
    """
    if op.get_context().as_sql:
        return (
            {c.name for c in col_specs},
            {ck_name for ck_name, _ in check_specs},
        )

    insp = sa.inspect(op.get_bind())
    actual_cols = {c["name"]: c for c in insp.get_columns(table_name)}
    actual_cks = {
        ck["name"] for ck in insp.get_check_constraints(table_name) if ck.get("name")
    }

    missing_cols: set[str] = set()
    for col_spec in col_specs:
        if col_spec.name not in actual_cols:
            missing_cols.add(col_spec.name)
            continue
        actual_col = actual_cols[col_spec.name]
        if bool(actual_col["nullable"]) is not col_spec.nullable:
            raise RuntimeError(
                f"Pre-existing column {table_name}.{col_spec.name} has "
                f"nullable={bool(actual_col['nullable'])}, expected {col_spec.nullable} "
                f"for revision {revision!r}."
            )
        if not _default_matches(actual_col.get("default"), col_spec.default):
            raise RuntimeError(
                f"Pre-existing column {table_name}.{col_spec.name} has incompatible "
                f"default {actual_col.get('default')!r}, expected {col_spec.default!r} "
                f"for revision {revision!r}."
            )

    missing_cks = {ck_name for ck_name, _ in check_specs if ck_name not in actual_cks}
    return missing_cols, missing_cks


def _add_pg_check_not_valid_and_validate(
    table_name: str, constraint_name: str, condition_sql: str
) -> None:
    """Adds a CheckConstraint as NOT VALID and validates it in a separate statement on PG."""
    op.execute(
        sa.text(
            f"ALTER TABLE {table_name} "
            f"ADD CONSTRAINT {constraint_name} CHECK ({condition_sql}) NOT VALID"
        )
    )
    op.execute(
        sa.text(f"ALTER TABLE {table_name} VALIDATE CONSTRAINT {constraint_name}")
    )


def _upgrade_ranking_policy_configs(dialect_name: str) -> None:
    """Applies additive scorecard policy columns and CheckConstraints to `ranking_policy_configs`."""
    missing_cols, missing_cks = _filter_missing_existing_table_deltas(
        "ranking_policy_configs",
        _RANKING_POLICY_0005_COL_SPECS,
        _RANKING_POLICY_0005_CHECKS,
    )
    if not missing_cols and not missing_cks:
        return

    columns_to_add: list[tuple[str, sa.Column[object]]] = [
        (
            "use_scorecard_ranking_inputs",
            sa.Column(
                "use_scorecard_ranking_inputs",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            ),
        ),
        (
            "driving_target_minutes",
            sa.Column(
                "driving_target_minutes",
                sa.Integer(),
                server_default=sa.text("390"),
                nullable=False,
            ),
        ),
        (
            "min_performance_shifts",
            sa.Column(
                "min_performance_shifts",
                sa.Integer(),
                server_default=sa.text("5"),
                nullable=False,
            ),
        ),
        (
            "morning_shift_start_time",
            sa.Column(
                "morning_shift_start_time",
                sa.Time(),
                server_default=sa.text("'06:00:00'"),
                nullable=False,
            ),
        ),
        (
            "afternoon_shift_start_time",
            sa.Column(
                "afternoon_shift_start_time",
                sa.Time(),
                server_default=sa.text("'14:30:00'"),
                nullable=False,
            ),
        ),
        (
            "shift_midpoint_cutoff_time",
            sa.Column(
                "shift_midpoint_cutoff_time",
                sa.Time(),
                server_default=sa.text("'12:00:00'"),
                nullable=False,
            ),
        ),
        (
            "short_shift_display_minutes",
            sa.Column(
                "short_shift_display_minutes",
                sa.Integer(),
                server_default=sa.text("360"),
                nullable=False,
            ),
        ),
        (
            "scorecard_drive_weight",
            sa.Column(
                "scorecard_drive_weight",
                sa.Numeric(precision=7, scale=4),
                server_default=sa.text("50.0000"),
                nullable=False,
            ),
        ),
        (
            "scorecard_on_time_weight",
            sa.Column(
                "scorecard_on_time_weight",
                sa.Numeric(precision=7, scale=4),
                server_default=sa.text("30.0000"),
                nullable=False,
            ),
        ),
        (
            "scorecard_speed_weight",
            sa.Column(
                "scorecard_speed_weight",
                sa.Numeric(precision=7, scale=4),
                server_default=sa.text("20.0000"),
                nullable=False,
            ),
        ),
        (
            "scorecard_target_weight",
            sa.Column(
                "scorecard_target_weight",
                sa.Numeric(precision=7, scale=4),
                server_default=sa.text("0.0000"),
                nullable=False,
            ),
        ),
        (
            "scorecard_incomplete_weight",
            sa.Column(
                "scorecard_incomplete_weight",
                sa.Numeric(precision=7, scale=4),
                server_default=sa.text("0.0000"),
                nullable=False,
            ),
        ),
    ]

    if dialect_name == "postgresql":
        for col_name, col_def in columns_to_add:
            if col_name in missing_cols:
                op.add_column("ranking_policy_configs", col_def)
        for ck_name, ck_sql in _RANKING_POLICY_0005_CHECKS:
            if ck_name in missing_cks:
                _add_pg_check_not_valid_and_validate(
                    "ranking_policy_configs", ck_name, ck_sql
                )
    else:
        with op.batch_alter_table("ranking_policy_configs") as batch_op:
            for col_name, col_def in columns_to_add:
                if col_name in missing_cols:
                    batch_op.add_column(col_def)
            for ck_name, ck_sql in _RANKING_POLICY_0005_CHECKS:
                if ck_name in missing_cks:
                    batch_op.create_check_constraint(ck_name, ck_sql)


def _upgrade_call_out_records(dialect_name: str) -> None:
    """Applies additive notice/timestamp columns and CheckConstraint to `call_out_records`."""
    missing_cols, missing_cks = _filter_missing_existing_table_deltas(
        "call_out_records", _CALL_OUT_0005_COL_SPECS, _CALL_OUT_0005_CHECKS
    )
    if not missing_cols and not missing_cks:
        return

    columns_to_add: list[tuple[str, sa.Column[object]]] = [
        (
            "scheduled_start_time",
            sa.Column(
                "scheduled_start_time", sa.DateTime(timezone=True), nullable=True
            ),
        ),
        (
            "cancelled_at",
            sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        ),
        (
            "notice_minutes",
            sa.Column("notice_minutes", sa.Integer(), nullable=True),
        ),
    ]

    if dialect_name == "postgresql":
        for col_name, col_def in columns_to_add:
            if col_name in missing_cols:
                op.add_column("call_out_records", col_def)
        for ck_name, ck_sql in _CALL_OUT_0005_CHECKS:
            if ck_name in missing_cks:
                _add_pg_check_not_valid_and_validate(
                    "call_out_records", ck_name, ck_sql
                )
    else:
        with op.batch_alter_table("call_out_records") as batch_op:
            for col_name, col_def in columns_to_add:
                if col_name in missing_cols:
                    batch_op.add_column(col_def)
            for ck_name, ck_sql in _CALL_OUT_0005_CHECKS:
                if ck_name in missing_cks:
                    batch_op.create_check_constraint(ck_name, ck_sql)


def _upgrade_tardiness_records(dialect_name: str) -> None:
    """Applies additive arrival/lateness columns and CheckConstraint to `tardiness_records`."""
    missing_cols, missing_cks = _filter_missing_existing_table_deltas(
        "tardiness_records", _TARDINESS_0005_COL_SPECS, _TARDINESS_0005_CHECKS
    )
    if not missing_cols and not missing_cks:
        return

    columns_to_add: list[tuple[str, sa.Column[object]]] = [
        (
            "scheduled_start_time",
            sa.Column(
                "scheduled_start_time", sa.DateTime(timezone=True), nullable=True
            ),
        ),
        (
            "actual_arrival_time",
            sa.Column("actual_arrival_time", sa.DateTime(timezone=True), nullable=True),
        ),
        (
            "minutes_late",
            sa.Column("minutes_late", sa.Integer(), nullable=True),
        ),
    ]

    if dialect_name == "postgresql":
        for col_name, col_def in columns_to_add:
            if col_name in missing_cols:
                op.add_column("tardiness_records", col_def)
        for ck_name, ck_sql in _TARDINESS_0005_CHECKS:
            if ck_name in missing_cks:
                _add_pg_check_not_valid_and_validate(
                    "tardiness_records", ck_name, ck_sql
                )
    else:
        with op.batch_alter_table("tardiness_records") as batch_op:
            for col_name, col_def in columns_to_add:
                if col_name in missing_cols:
                    batch_op.add_column(col_def)
            for ck_name, ck_sql in _TARDINESS_0005_CHECKS:
                if ck_name in missing_cks:
                    batch_op.create_check_constraint(ck_name, ck_sql)


def upgrade() -> None:
    """Applies the deltas-only 0005 driver performance scorecards migration."""
    _apply_pg_ddl_timeouts()
    dialect_name = op.get_context().dialect.name

    # 1. Additive columns & phased NOT VALID -> VALIDATE CheckConstraints on existing tables
    _upgrade_ranking_policy_configs(dialect_name)
    _upgrade_call_out_records(dialect_name)
    _upgrade_tardiness_records(dialect_name)

    # 2. Create 12 normalized performance tables (zero FKs to driver_profiles; zero CASCADE)
    existing_tables = _existing_tables_online()

    # 2.1 samsara_import_batches
    if "samsara_import_batches" not in existing_tables:
        op.create_table(
            "samsara_import_batches",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column(
                "status",
                sa.String(length=24),
                server_default=sa.text("'preview'"),
                nullable=False,
            ),
            sa.Column("window_start_date", sa.Date(), nullable=False),
            sa.Column("window_end_date", sa.Date(), nullable=False),
            sa.Column(
                "source_basenames_json",
                _JSONB_TYPE,
                server_default=sa.text("'[]'"),
                nullable=False,
            ),
            sa.Column(
                "file_sha256_hashes_json",
                _JSONB_TYPE,
                server_default=sa.text("'{}'"),
                nullable=False,
            ),
            sa.Column("content_set_digest", sa.String(length=128), nullable=False),
            sa.Column(
                "reconciliation_json",
                _JSONB_TYPE,
                server_default=sa.text("'{}'"),
                nullable=False,
            ),
            sa.Column(
                "inserted_shift_count",
                sa.Integer(),
                server_default=sa.text("0"),
                nullable=False,
            ),
            sa.Column(
                "updated_shift_count",
                sa.Integer(),
                server_default=sa.text("0"),
                nullable=False,
            ),
            sa.Column(
                "unchanged_shift_count",
                sa.Integer(),
                server_default=sa.text("0"),
                nullable=False,
            ),
            sa.Column(
                "skipped_shift_count",
                sa.Integer(),
                server_default=sa.text("0"),
                nullable=False,
            ),
            sa.Column("preview_digest", sa.String(length=128), nullable=False),
            sa.Column(
                "yellow_acknowledgements_json",
                _JSONB_TYPE,
                server_default=sa.text("'{}'"),
                nullable=False,
            ),
            sa.Column("actor", sa.String(length=128), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column("committed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("rolled_back_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("rolled_back_by", sa.String(length=128), nullable=True),
            sa.Column(
                "version",
                sa.Integer(),
                server_default=sa.text("1"),
                nullable=False,
            ),
            sa.CheckConstraint(
                "status IN ('preview', 'committed', 'rolled_back')",
                name="ck_samsara_import_batches_status",
            ),
            sa.CheckConstraint(
                "window_start_date <= window_end_date",
                name="ck_samsara_import_batches_window_order",
            ),
            sa.CheckConstraint(
                "inserted_shift_count >= 0",
                name="ck_samsara_import_batches_ins_cnt_non_neg",
            ),
            sa.CheckConstraint(
                "updated_shift_count >= 0",
                name="ck_samsara_import_batches_upd_cnt_non_neg",
            ),
            sa.CheckConstraint(
                "unchanged_shift_count >= 0",
                name="ck_samsara_import_batches_unch_cnt_non_neg",
            ),
            sa.CheckConstraint(
                "skipped_shift_count >= 0",
                name="ck_samsara_import_batches_skip_cnt_non_neg",
            ),
            sa.CheckConstraint(
                "version >= 1",
                name="ck_samsara_import_batches_version_pos",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_samsara_import_batches"),
        )
    else:
        _assert_existing_table_compatible_online("samsara_import_batches")
    _ensure_index(
        "ix_samsara_import_batches_window",
        "samsara_import_batches",
        ["window_start_date", "window_end_date"],
    )
    _ensure_index(
        "ix_samsara_import_batches_status",
        "samsara_import_batches",
        ["status"],
    )
    _ensure_index(
        "uq_samsara_import_batches_active_committed",
        "samsara_import_batches",
        ["content_set_digest", "window_start_date", "window_end_date"],
        unique=True,
        where_sql="status = 'committed'",
    )

    # 2.2 performance_archived_drivers
    if "performance_archived_drivers" not in existing_tables:
        op.create_table(
            "performance_archived_drivers",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("display_label", sa.String(length=128), nullable=False),
            sa.Column("normalized_label", sa.String(length=128), nullable=False),
            sa.Column("samsara_driver_id", sa.String(length=128), nullable=True),
            sa.Column("created_by", sa.String(length=128), nullable=False),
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
                "length(trim(display_label)) > 0",
                name="ck_perf_archived_drivers_label_non_empty",
            ),
            sa.CheckConstraint(
                "length(trim(normalized_label)) > 0",
                name="ck_perf_archived_drivers_norm_non_empty",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_performance_archived_drivers"),
        )
    else:
        _assert_existing_table_compatible_online("performance_archived_drivers")
    _ensure_index(
        "ix_perf_archived_drivers_normalized_label",
        "performance_archived_drivers",
        ["normalized_label"],
    )
    _ensure_index(
        "uq_perf_archived_drivers_samsara_id",
        "performance_archived_drivers",
        ["samsara_driver_id"],
        unique=True,
        where_sql="samsara_driver_id IS NOT NULL",
    )

    # 2.3 samsara_driver_mappings
    if "samsara_driver_mappings" not in existing_tables:
        op.create_table(
            "samsara_driver_mappings",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("source_key", sa.String(length=160), nullable=False),
            sa.Column("source_label", sa.String(length=128), nullable=False),
            sa.Column("samsara_driver_id", sa.String(length=128), nullable=True),
            sa.Column("scheduler_driver_name", sa.String(length=64), nullable=True),
            sa.Column("archived_driver_id", sa.Integer(), nullable=True),
            sa.Column("actor", sa.String(length=128), nullable=False),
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
            sa.Column(
                "version",
                sa.Integer(),
                server_default=sa.text("1"),
                nullable=False,
            ),
            sa.CheckConstraint(
                "length(trim(source_key)) > 0",
                name="ck_samsara_driver_mappings_src_key_non_empty",
            ),
            sa.CheckConstraint(
                "(scheduler_driver_name IS NOT NULL AND length(trim(scheduler_driver_name)) > 0 "
                "AND archived_driver_id IS NULL) OR "
                "(scheduler_driver_name IS NULL AND archived_driver_id IS NOT NULL)",
                name="ck_samsara_driver_mappings_exactly_one_target",
            ),
            sa.CheckConstraint(
                "version >= 1",
                name="ck_samsara_driver_mappings_version_pos",
            ),
            sa.ForeignKeyConstraint(
                ["archived_driver_id"],
                ["performance_archived_drivers.id"],
                name="fk_samsara_driver_mappings_archived_driver_id",
                ondelete="RESTRICT",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_samsara_driver_mappings"),
            sa.UniqueConstraint(
                "source_key", name="uq_samsara_driver_mappings_source_key"
            ),
        )
    else:
        _assert_existing_table_compatible_online("samsara_driver_mappings")
    _ensure_index(
        "ix_samsara_driver_mappings_scheduler_name",
        "samsara_driver_mappings",
        ["scheduler_driver_name"],
    )
    _ensure_index(
        "ix_samsara_driver_mappings_archived_id",
        "samsara_driver_mappings",
        ["archived_driver_id"],
    )

    # 2.4 samsara_shift_records
    if "samsara_shift_records" not in existing_tables:
        op.create_table(
            "samsara_shift_records",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("canonical_driver_key", sa.String(length=160), nullable=False),
            sa.Column("shift_date", sa.Date(), nullable=False),
            sa.Column("on_duty_start_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "first_drive_departure_at",
                sa.DateTime(timezone=True),
                nullable=True,
            ),
            sa.Column(
                "last_drive_return_at", sa.DateTime(timezone=True), nullable=True
            ),
            sa.Column("off_duty_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("driving_seconds", sa.Integer(), nullable=False),
            sa.Column(
                "break_seconds",
                sa.Integer(),
                server_default=sa.text("0"),
                nullable=False,
            ),
            sa.Column(
                "speeding_seconds",
                sa.Integer(),
                server_default=sa.text("0"),
                nullable=False,
            ),
            sa.Column("on_duty_seconds", sa.Integer(), nullable=True),
            sa.Column("speed_tracked_seconds", sa.Integer(), nullable=True),
            sa.Column(
                "displayed_speeding_pct",
                sa.Numeric(precision=6, scale=3),
                nullable=True,
            ),
            sa.Column(
                "duty_record_incomplete",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            ),
            sa.Column(
                "quality_codes_json",
                _JSONB_TYPE,
                server_default=sa.text("'[]'"),
                nullable=False,
            ),
            sa.Column("data_notes_sanitized", sa.Text(), nullable=True),
            sa.Column("samsara_shift_id", sa.String(length=128), nullable=True),
            sa.Column("natural_shift_key", sa.String(length=256), nullable=False),
            sa.Column("source_import_batch_id", sa.Integer(), nullable=False),
            sa.Column("last_updated_batch_id", sa.Integer(), nullable=False),
            sa.Column(
                "version",
                sa.Integer(),
                server_default=sa.text("1"),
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
                "driving_seconds >= 0",
                name="ck_samsara_shift_records_drive_non_neg",
            ),
            sa.CheckConstraint(
                "break_seconds >= 0",
                name="ck_samsara_shift_records_break_non_neg",
            ),
            sa.CheckConstraint(
                "speeding_seconds >= 0",
                name="ck_samsara_shift_records_speed_non_neg",
            ),
            sa.CheckConstraint(
                "on_duty_seconds IS NULL OR on_duty_seconds >= 0",
                name="ck_samsara_shift_records_duty_non_neg",
            ),
            sa.CheckConstraint(
                "speed_tracked_seconds IS NULL OR speed_tracked_seconds >= 0",
                name="ck_samsara_shift_records_tracked_non_neg",
            ),
            sa.CheckConstraint(
                "speed_tracked_seconds IS NULL OR speeding_seconds <= speed_tracked_seconds",
                name="ck_samsara_shift_records_speed_lte_tracked",
            ),
            sa.CheckConstraint(
                "displayed_speeding_pct IS NULL OR "
                "(displayed_speeding_pct >= 0 AND displayed_speeding_pct <= 100)",
                name="ck_samsara_shift_records_disp_pct_range",
            ),
            sa.CheckConstraint(
                "version >= 1",
                name="ck_samsara_shift_records_version_pos",
            ),
            sa.ForeignKeyConstraint(
                ["source_import_batch_id"],
                ["samsara_import_batches.id"],
                name="fk_samsara_shift_records_source_batch_id",
                ondelete="RESTRICT",
            ),
            sa.ForeignKeyConstraint(
                ["last_updated_batch_id"],
                ["samsara_import_batches.id"],
                name="fk_samsara_shift_records_last_batch_id",
                ondelete="RESTRICT",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_samsara_shift_records"),
            sa.UniqueConstraint(
                "natural_shift_key", name="uq_samsara_shift_records_natural_key"
            ),
        )
    else:
        _assert_existing_table_compatible_online("samsara_shift_records")
    _ensure_index(
        "ix_samsara_shift_records_driver_date",
        "samsara_shift_records",
        ["canonical_driver_key", "shift_date"],
    )
    _ensure_index(
        "ix_samsara_shift_records_shift_date",
        "samsara_shift_records",
        ["shift_date"],
    )
    _ensure_index(
        "ix_samsara_shift_records_source_batch",
        "samsara_shift_records",
        ["source_import_batch_id"],
    )
    _ensure_index(
        "ix_samsara_shift_records_last_batch",
        "samsara_shift_records",
        ["last_updated_batch_id"],
    )
    _ensure_index(
        "uq_samsara_shift_records_samsara_id",
        "samsara_shift_records",
        ["samsara_shift_id"],
        unique=True,
        where_sql="samsara_shift_id IS NOT NULL",
    )

    # 2.5 samsara_shift_revisions (NO FK to samsara_shift_records so rollback can delete inserted shifts)
    if "samsara_shift_revisions" not in existing_tables:
        op.create_table(
            "samsara_shift_revisions",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("batch_id", sa.Integer(), nullable=False),
            sa.Column("logical_shift_key", sa.String(length=256), nullable=False),
            sa.Column("sequence_no", sa.Integer(), nullable=False),
            sa.Column("operation", sa.String(length=16), nullable=False),
            sa.Column("before_json", _JSONB_TYPE, nullable=True),
            sa.Column("after_json", _JSONB_TYPE, nullable=False),
            sa.Column("resulting_version", sa.Integer(), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.CheckConstraint(
                "sequence_no >= 1",
                name="ck_samsara_shift_revisions_seq_pos",
            ),
            sa.CheckConstraint(
                "operation IN ('insert', 'update')",
                name="ck_samsara_shift_revisions_operation",
            ),
            sa.CheckConstraint(
                "resulting_version >= 1",
                name="ck_samsara_shift_revisions_version_pos",
            ),
            sa.ForeignKeyConstraint(
                ["batch_id"],
                ["samsara_import_batches.id"],
                name="fk_samsara_shift_revisions_batch_id",
                ondelete="RESTRICT",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_samsara_shift_revisions"),
            sa.UniqueConstraint(
                "batch_id",
                "logical_shift_key",
                "sequence_no",
                name="uq_samsara_shift_revisions_batch_key_seq",
            ),
        )
    else:
        _assert_existing_table_compatible_online("samsara_shift_revisions")
    _ensure_index(
        "ix_samsara_shift_revisions_batch_id",
        "samsara_shift_revisions",
        ["batch_id"],
    )
    _ensure_index(
        "ix_samsara_shift_revisions_logical_key",
        "samsara_shift_revisions",
        ["logical_shift_key"],
    )

    # 2.6 samsara_driver_summaries
    if "samsara_driver_summaries" not in existing_tables:
        op.create_table(
            "samsara_driver_summaries",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("batch_id", sa.Integer(), nullable=False),
            sa.Column("source_identity_key", sa.String(length=160), nullable=False),
            sa.Column("source_driver_name", sa.String(length=128), nullable=False),
            sa.Column("resolved_driver_key", sa.String(length=160), nullable=True),
            sa.Column("driver_status", sa.String(length=32), nullable=False),
            sa.Column("window_start_date", sa.Date(), nullable=False),
            sa.Column("window_end_date", sa.Date(), nullable=False),
            sa.Column(
                "total_shifts_worked",
                sa.Integer(),
                server_default=sa.text("0"),
                nullable=False,
            ),
            sa.Column(
                "total_drive_seconds",
                sa.Integer(),
                server_default=sa.text("0"),
                nullable=False,
            ),
            sa.Column("avg_drive_seconds", sa.Integer(), nullable=True),
            sa.Column("avg_on_duty_seconds", sa.Integer(), nullable=True),
            sa.Column("avg_break_seconds", sa.Integer(), nullable=True),
            sa.Column("total_speeding_seconds", sa.Integer(), nullable=True),
            sa.Column(
                "pooled_speeding_pct",
                sa.Numeric(precision=7, scale=4),
                nullable=True,
            ),
            sa.Column(
                "speeding_pct_precision",
                sa.Integer(),
                server_default=sa.text("2"),
                nullable=False,
            ),
            sa.Column("shifts_gte_6h", sa.Integer(), nullable=True),
            sa.Column(
                "pct_meeting_6h30_target",
                sa.Numeric(precision=6, scale=3),
                nullable=True,
            ),
            sa.Column("shifts_lt_6h", sa.Integer(), nullable=True),
            sa.Column("shifts_lt_4h", sa.Integer(), nullable=True),
            sa.Column(
                "validation_result",
                sa.String(length=24),
                server_default=sa.text("'unvalidated'"),
                nullable=False,
            ),
            sa.Column("covered_row_fingerprint", sa.String(length=128), nullable=True),
            sa.Column(
                "raw_summary_json",
                _JSONB_TYPE,
                server_default=sa.text("'{}'"),
                nullable=False,
            ),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.CheckConstraint(
                "window_start_date <= window_end_date",
                name="ck_samsara_driver_summaries_window_order",
            ),
            sa.CheckConstraint(
                "total_shifts_worked >= 0",
                name="ck_samsara_driver_summaries_shifts_non_neg",
            ),
            sa.CheckConstraint(
                "total_drive_seconds >= 0",
                name="ck_samsara_driver_summaries_drive_non_neg",
            ),
            sa.CheckConstraint(
                "avg_drive_seconds IS NULL OR avg_drive_seconds >= 0",
                name="ck_samsara_driver_summaries_avg_drv_non_neg",
            ),
            sa.CheckConstraint(
                "avg_on_duty_seconds IS NULL OR avg_on_duty_seconds >= 0",
                name="ck_samsara_driver_summaries_avg_duty_non_neg",
            ),
            sa.CheckConstraint(
                "avg_break_seconds IS NULL OR avg_break_seconds >= 0",
                name="ck_samsara_driver_summaries_avg_brk_non_neg",
            ),
            sa.CheckConstraint(
                "total_speeding_seconds IS NULL OR total_speeding_seconds >= 0",
                name="ck_samsara_driver_summaries_spd_non_neg",
            ),
            sa.CheckConstraint(
                "pooled_speeding_pct IS NULL OR "
                "(pooled_speeding_pct >= 0 AND pooled_speeding_pct <= 100)",
                name="ck_samsara_driver_summaries_spd_pct_range",
            ),
            sa.CheckConstraint(
                "speeding_pct_precision >= 0 AND speeding_pct_precision <= 6",
                name="ck_samsara_driver_summaries_spd_prec_range",
            ),
            sa.CheckConstraint(
                "shifts_gte_6h IS NULL OR shifts_gte_6h >= 0",
                name="ck_samsara_driver_summaries_gte6h_non_neg",
            ),
            sa.CheckConstraint(
                "pct_meeting_6h30_target IS NULL OR "
                "(pct_meeting_6h30_target >= 0 AND pct_meeting_6h30_target <= 100)",
                name="ck_samsara_driver_summaries_pct630_range",
            ),
            sa.CheckConstraint(
                "shifts_lt_6h IS NULL OR shifts_lt_6h >= 0",
                name="ck_samsara_driver_summaries_lt6h_non_neg",
            ),
            sa.CheckConstraint(
                "shifts_lt_4h IS NULL OR shifts_lt_4h >= 0",
                name="ck_samsara_driver_summaries_lt4h_non_neg",
            ),
            sa.CheckConstraint(
                "validation_result IN ('validated', 'mismatched', 'unvalidated', 'skipped')",
                name="ck_samsara_driver_summaries_val_result",
            ),
            sa.ForeignKeyConstraint(
                ["batch_id"],
                ["samsara_import_batches.id"],
                name="fk_samsara_driver_summaries_batch_id",
                ondelete="RESTRICT",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_samsara_driver_summaries"),
            sa.UniqueConstraint(
                "batch_id",
                "source_identity_key",
                name="uq_samsara_driver_summaries_batch_src",
            ),
        )
    else:
        _assert_existing_table_compatible_online("samsara_driver_summaries")
    _ensure_index(
        "ix_samsara_driver_summaries_driver_window",
        "samsara_driver_summaries",
        ["resolved_driver_key", "window_start_date", "window_end_date"],
    )

    # 2.7 samsara_hub_summaries
    if "samsara_hub_summaries" not in existing_tables:
        op.create_table(
            "samsara_hub_summaries",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("batch_id", sa.Integer(), nullable=False),
            sa.Column("metric_name", sa.String(length=128), nullable=False),
            sa.Column("value_text", sa.String(length=128), nullable=False),
            sa.Column(
                "numeric_value", sa.Numeric(precision=14, scale=4), nullable=True
            ),
            sa.Column(
                "unit",
                sa.String(length=32),
                server_default=sa.text("''"),
                nullable=False,
            ),
            sa.Column(
                "basis_note",
                sa.Text(),
                server_default=sa.text("''"),
                nullable=False,
            ),
            sa.Column("validation_delta_json", _JSONB_TYPE, nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.CheckConstraint(
                "length(trim(metric_name)) > 0",
                name="ck_samsara_hub_summaries_metric_non_empty",
            ),
            sa.ForeignKeyConstraint(
                ["batch_id"],
                ["samsara_import_batches.id"],
                name="fk_samsara_hub_summaries_batch_id",
                ondelete="RESTRICT",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_samsara_hub_summaries"),
            sa.UniqueConstraint(
                "batch_id",
                "metric_name",
                name="uq_samsara_hub_summaries_batch_metric",
            ),
        )
    else:
        _assert_existing_table_compatible_online("samsara_hub_summaries")
    _ensure_index(
        "ix_samsara_hub_summaries_batch_id",
        "samsara_hub_summaries",
        ["batch_id"],
    )

    # 2.8 performance_exceptions
    if "performance_exceptions" not in existing_tables:
        op.create_table(
            "performance_exceptions",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("canonical_driver_key", sa.String(length=160), nullable=False),
            sa.Column("shift_date", sa.Date(), nullable=False),
            sa.Column("schedule_calendar_date", sa.String(length=16), nullable=True),
            sa.Column("schedule_vehicle", sa.String(length=16), nullable=True),
            sa.Column("schedule_shift_key", sa.String(length=32), nullable=True),
            sa.Column("samsara_shift_record_id", sa.Integer(), nullable=True),
            sa.Column("logical_shift_key", sa.String(length=256), nullable=True),
            sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("duration_minutes", sa.Integer(), nullable=True),
            sa.Column("category", sa.String(length=32), nullable=False),
            sa.Column("custom_reason", sa.String(length=255), nullable=True),
            sa.Column(
                "notes",
                sa.Text(),
                server_default=sa.text("''"),
                nullable=False,
            ),
            sa.Column(
                "is_excused",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            ),
            sa.Column(
                "exclude_from_attendance",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            ),
            sa.Column(
                "exclude_from_punctuality",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            ),
            sa.Column(
                "exclude_from_drive_time",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            ),
            sa.Column(
                "exclude_from_target_rate",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            ),
            sa.Column(
                "exclude_from_incomplete_rate",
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
                "version",
                sa.Integer(),
                server_default=sa.text("1"),
                nullable=False,
            ),
            sa.Column("created_by", sa.String(length=128), nullable=False),
            sa.Column("updated_by", sa.String(length=128), nullable=False),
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
                "duration_minutes IS NULL OR duration_minutes >= 0",
                name="ck_perf_exceptions_duration_non_neg",
            ),
            sa.CheckConstraint(
                "category IN ("
                "'tardiness', 'absence', 'late_cancellation', 'early_departure', "
                "'incomplete_shift', 'vehicle_failure', 'weather_interruption', "
                "'mandatory_meeting', 'training', 'management_directed', "
                "'safety_fatigue_return', 'other')",
                name="ck_perf_exceptions_category",
            ),
            sa.CheckConstraint(
                "category != 'other' OR "
                "(custom_reason IS NOT NULL AND length(trim(custom_reason)) > 0)",
                name="ck_perf_exceptions_other_custom_reason",
            ),
            sa.CheckConstraint(
                "version >= 1",
                name="ck_perf_exceptions_version_pos",
            ),
            sa.ForeignKeyConstraint(
                ["samsara_shift_record_id"],
                ["samsara_shift_records.id"],
                name="fk_perf_exceptions_samsara_shift_id",
                ondelete="SET NULL",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_performance_exceptions"),
        )
    else:
        _assert_existing_table_compatible_online("performance_exceptions")
    _ensure_index(
        "ix_perf_exceptions_driver_date",
        "performance_exceptions",
        ["canonical_driver_key", "shift_date"],
    )
    _ensure_index(
        "ix_perf_exceptions_shift_record_id",
        "performance_exceptions",
        ["samsara_shift_record_id"],
    )
    _ensure_index(
        "ix_perf_exceptions_logical_shift_key",
        "performance_exceptions",
        ["logical_shift_key"],
    )

    # 2.9 performance_exception_audit_logs
    if "performance_exception_audit_logs" not in existing_tables:
        op.create_table(
            "performance_exception_audit_logs",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("exception_id", sa.Integer(), nullable=False),
            sa.Column("actor", sa.String(length=128), nullable=False),
            sa.Column("action", sa.String(length=32), nullable=False),
            sa.Column("before_json", _JSONB_TYPE, nullable=True),
            sa.Column("after_json", _JSONB_TYPE, nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.CheckConstraint(
                "action IN ('create', 'update', 'reclassify', 'soft_delete', 'restore')",
                name="ck_perf_exc_audit_logs_action",
            ),
            sa.ForeignKeyConstraint(
                ["exception_id"],
                ["performance_exceptions.id"],
                name="fk_perf_exc_audit_logs_exception_id",
                ondelete="RESTRICT",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_performance_exception_audit_logs"),
        )
    else:
        _assert_existing_table_compatible_online("performance_exception_audit_logs")
    _ensure_index(
        "ix_perf_exc_audit_logs_exc_time_id",
        "performance_exception_audit_logs",
        ["exception_id", "created_at", "id"],
    )

    # 2.10 driver_coaching_records
    if "driver_coaching_records" not in existing_tables:
        op.create_table(
            "driver_coaching_records",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("canonical_driver_key", sa.String(length=160), nullable=False),
            sa.Column("coaching_date", sa.Date(), nullable=False),
            sa.Column("agreed_objectives", sa.Text(), nullable=False),
            sa.Column(
                "manager_notes",
                sa.Text(),
                server_default=sa.text("''"),
                nullable=False,
            ),
            sa.Column("follow_up_date", sa.Date(), nullable=True),
            sa.Column(
                "completion_status",
                sa.String(length=24),
                server_default=sa.text("'Open'"),
                nullable=False,
            ),
            sa.Column("created_by", sa.String(length=128), nullable=False),
            sa.Column("updated_by", sa.String(length=128), nullable=False),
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
            sa.Column(
                "version",
                sa.Integer(),
                server_default=sa.text("1"),
                nullable=False,
            ),
            sa.CheckConstraint(
                "length(trim(agreed_objectives)) > 0",
                name="ck_driver_coaching_objectives_non_empty",
            ),
            sa.CheckConstraint(
                "follow_up_date IS NULL OR follow_up_date >= coaching_date",
                name="ck_driver_coaching_followup_gte_date",
            ),
            sa.CheckConstraint(
                "completion_status IN ('Open', 'In Progress', 'Completed')",
                name="ck_driver_coaching_status",
            ),
            sa.CheckConstraint(
                "version >= 1",
                name="ck_driver_coaching_version_pos",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_driver_coaching_records"),
        )
    else:
        _assert_existing_table_compatible_online("driver_coaching_records")
    _ensure_index(
        "ix_driver_coaching_records_driver_date",
        "driver_coaching_records",
        ["canonical_driver_key", "coaching_date"],
    )

    # 2.11 performance_review_snapshots
    if "performance_review_snapshots" not in existing_tables:
        op.create_table(
            "performance_review_snapshots",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("canonical_driver_key", sa.String(length=160), nullable=False),
            sa.Column("as_of_date", sa.Date(), nullable=False),
            sa.Column("window_start_date", sa.Date(), nullable=False),
            sa.Column("window_end_date", sa.Date(), nullable=False),
            sa.Column("actor", sa.String(length=128), nullable=False),
            sa.Column("snapshot_payload_json", _JSONB_TYPE, nullable=False),
            sa.Column("coaching_record_id", sa.Integer(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.CheckConstraint(
                "window_start_date <= window_end_date",
                name="ck_perf_review_snapshots_window_order",
            ),
            sa.ForeignKeyConstraint(
                ["coaching_record_id"],
                ["driver_coaching_records.id"],
                name="fk_perf_review_snapshots_coaching_id",
                ondelete="SET NULL",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_performance_review_snapshots"),
        )
    else:
        _assert_existing_table_compatible_online("performance_review_snapshots")
    _ensure_index(
        "ix_perf_review_snapshots_driver_as_of",
        "performance_review_snapshots",
        ["canonical_driver_key", "as_of_date"],
    )
    _ensure_index(
        "ix_perf_review_snapshots_coaching_id",
        "performance_review_snapshots",
        ["coaching_record_id"],
    )

    # 2.12 ranking_snapshots
    if "ranking_snapshots" not in existing_tables:
        op.create_table(
            "ranking_snapshots",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("event_id", sa.String(length=128), nullable=False),
            sa.Column("cause", sa.String(length=64), nullable=False),
            sa.Column("import_batch_id", sa.Integer(), nullable=True),
            sa.Column("actor", sa.String(length=128), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column("window_start_date", sa.Date(), nullable=False),
            sa.Column("window_end_date", sa.Date(), nullable=False),
            sa.Column("ranking_mode", sa.String(length=24), nullable=False),
            sa.Column("policy_json", _JSONB_TYPE, nullable=False),
            sa.Column("weights_json", _JSONB_TYPE, nullable=False),
            sa.Column("input_summary_json", _JSONB_TYPE, nullable=False),
            sa.Column("driver_entries_json", _JSONB_TYPE, nullable=False),
            sa.CheckConstraint(
                "window_start_date <= window_end_date",
                name="ck_ranking_snapshots_window_order",
            ),
            sa.CheckConstraint(
                "ranking_mode IN ('legacy', 'scorecard')",
                name="ck_ranking_snapshots_mode",
            ),
            sa.ForeignKeyConstraint(
                ["import_batch_id"],
                ["samsara_import_batches.id"],
                name="fk_ranking_snapshots_import_batch_id",
                ondelete="SET NULL",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_ranking_snapshots"),
            sa.UniqueConstraint("event_id", name="uq_ranking_snapshots_event_id"),
        )
    else:
        _assert_existing_table_compatible_online("ranking_snapshots")
    _ensure_index(
        "ix_ranking_snapshots_created_at",
        "ranking_snapshots",
        ["created_at"],
    )
    _ensure_index(
        "ix_ranking_snapshots_import_batch_id",
        "ranking_snapshots",
        ["import_batch_id"],
    )


def downgrade() -> None:
    """Reverses the 0005 migration cleanly in dependency-reversed order without touching 0004 objects."""
    _apply_pg_ddl_timeouts()
    dialect_name = op.get_context().dialect.name

    # 1. Drop 12 new performance tables & indexes in strict reverse dependency order
    op.drop_index(
        "ix_ranking_snapshots_import_batch_id", table_name="ranking_snapshots"
    )
    op.drop_index("ix_ranking_snapshots_created_at", table_name="ranking_snapshots")
    op.drop_table("ranking_snapshots")

    op.drop_index(
        "ix_perf_review_snapshots_coaching_id",
        table_name="performance_review_snapshots",
    )
    op.drop_index(
        "ix_perf_review_snapshots_driver_as_of",
        table_name="performance_review_snapshots",
    )
    op.drop_table("performance_review_snapshots")

    op.drop_index(
        "ix_driver_coaching_records_driver_date",
        table_name="driver_coaching_records",
    )
    op.drop_table("driver_coaching_records")

    op.drop_index(
        "ix_perf_exc_audit_logs_exc_time_id",
        table_name="performance_exception_audit_logs",
    )
    op.drop_table("performance_exception_audit_logs")

    op.drop_index(
        "ix_perf_exceptions_logical_shift_key",
        table_name="performance_exceptions",
    )
    op.drop_index(
        "ix_perf_exceptions_shift_record_id",
        table_name="performance_exceptions",
    )
    op.drop_index("ix_perf_exceptions_driver_date", table_name="performance_exceptions")
    op.drop_table("performance_exceptions")

    op.drop_index(
        "ix_samsara_hub_summaries_batch_id", table_name="samsara_hub_summaries"
    )
    op.drop_table("samsara_hub_summaries")

    op.drop_index(
        "ix_samsara_driver_summaries_driver_window",
        table_name="samsara_driver_summaries",
    )
    op.drop_table("samsara_driver_summaries")

    op.drop_index(
        "ix_samsara_shift_revisions_logical_key",
        table_name="samsara_shift_revisions",
    )
    op.drop_index(
        "ix_samsara_shift_revisions_batch_id",
        table_name="samsara_shift_revisions",
    )
    op.drop_table("samsara_shift_revisions")

    op.drop_index(
        "uq_samsara_shift_records_samsara_id", table_name="samsara_shift_records"
    )
    op.drop_index(
        "ix_samsara_shift_records_last_batch", table_name="samsara_shift_records"
    )
    op.drop_index(
        "ix_samsara_shift_records_source_batch",
        table_name="samsara_shift_records",
    )
    op.drop_index(
        "ix_samsara_shift_records_shift_date", table_name="samsara_shift_records"
    )
    op.drop_index(
        "ix_samsara_shift_records_driver_date",
        table_name="samsara_shift_records",
    )
    op.drop_table("samsara_shift_records")

    op.drop_index(
        "ix_samsara_driver_mappings_archived_id",
        table_name="samsara_driver_mappings",
    )
    op.drop_index(
        "ix_samsara_driver_mappings_scheduler_name",
        table_name="samsara_driver_mappings",
    )
    op.drop_table("samsara_driver_mappings")

    op.drop_index(
        "uq_perf_archived_drivers_samsara_id",
        table_name="performance_archived_drivers",
    )
    op.drop_index(
        "ix_perf_archived_drivers_normalized_label",
        table_name="performance_archived_drivers",
    )
    op.drop_table("performance_archived_drivers")

    op.drop_index(
        "uq_samsara_import_batches_active_committed",
        table_name="samsara_import_batches",
    )
    op.drop_index(
        "ix_samsara_import_batches_status", table_name="samsara_import_batches"
    )
    op.drop_index(
        "ix_samsara_import_batches_window", table_name="samsara_import_batches"
    )
    op.drop_table("samsara_import_batches")

    # 2. Remove 0005 additive columns & CheckConstraint from tardiness_records
    if dialect_name == "postgresql":
        op.drop_constraint(
            "ck_tardiness_records_minutes_late_non_neg",
            "tardiness_records",
            type_="check",
        )
        op.drop_column("tardiness_records", "minutes_late")
        op.drop_column("tardiness_records", "actual_arrival_time")
        op.drop_column("tardiness_records", "scheduled_start_time")
    else:
        with op.batch_alter_table("tardiness_records") as batch_op:
            batch_op.drop_constraint(
                "ck_tardiness_records_minutes_late_non_neg", type_="check"
            )
            batch_op.drop_column("minutes_late")
            batch_op.drop_column("actual_arrival_time")
            batch_op.drop_column("scheduled_start_time")

    # 3. Remove 0005 additive columns & CheckConstraint from call_out_records
    if dialect_name == "postgresql":
        op.drop_constraint(
            "ck_call_out_records_notice_minutes_non_neg",
            "call_out_records",
            type_="check",
        )
        op.drop_column("call_out_records", "notice_minutes")
        op.drop_column("call_out_records", "cancelled_at")
        op.drop_column("call_out_records", "scheduled_start_time")
    else:
        with op.batch_alter_table("call_out_records") as batch_op:
            batch_op.drop_constraint(
                "ck_call_out_records_notice_minutes_non_neg", type_="check"
            )
            batch_op.drop_column("notice_minutes")
            batch_op.drop_column("cancelled_at")
            batch_op.drop_column("scheduled_start_time")

    # 4. Remove 0005 additive columns & 9 CheckConstraints from ranking_policy_configs
    if dialect_name == "postgresql":
        for ck_name, _ in reversed(_RANKING_POLICY_0005_CHECKS):
            op.drop_constraint(ck_name, "ranking_policy_configs", type_="check")
        for col_spec in reversed(_RANKING_POLICY_0005_COL_SPECS):
            op.drop_column("ranking_policy_configs", col_spec.name)
    else:
        with op.batch_alter_table("ranking_policy_configs") as batch_op:
            for ck_name, _ in reversed(_RANKING_POLICY_0005_CHECKS):
                batch_op.drop_constraint(ck_name, type_="check")
            for col_spec in reversed(_RANKING_POLICY_0005_COL_SPECS):
                batch_op.drop_column(col_spec.name)
