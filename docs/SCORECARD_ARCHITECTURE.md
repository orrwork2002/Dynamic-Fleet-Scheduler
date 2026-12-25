# Driver Performance Scorecards — Architecture & Recovery Reference

This document describes the module boundaries, mathematical contracts, security/privacy controls, concurrency/audit guarantees, and Alembic `0005` schema/recovery runbook for **Driver Performance Scorecards, Samsara Imports, and Ranking Integration**.

For day-to-day Dispatch Manager operations, see [SCORECARD_MANAGER_GUIDE.md](SCORECARD_MANAGER_GUIDE.md).

---

## 1. Layering & Module Boundaries

The scorecard subsystem follows a strict unidirectional dependency hierarchy:

1. **Pure Domain, Calculation & Export Layer** *(zero `streamlit`, zero `sqlalchemy`)*:
   - [src/performance_models.py](../src/performance_models.py) — Frozen dataclasses and enums (`CanonicalDriverIdentity`, `DateWindow`, `SamsaraShiftRecordDTO`, `PerformanceExceptionDTO`, `ExceptionExclusionFlags`, `DriverScorecardProjection`, `HubOverviewProjection`, `EmployeePrintScorecardDTO`, `RankingSnapshotDTO`, `ImportPreviewResult`).
   - [src/performance_engine.py](../src/performance_engine.py) — Deterministic integer-second reductions, half-up display rounding, duty-completeness isolation, departure delay bounds, and CSV 1/CSV 3 reconciliation under `±2 min` / `±0.02 pp` inclusive tolerances.
   - [src/ranking_engine.py](../src/ranking_engine.py) — Weighted ranking evaluation across Legacy and Scorecard modes (`evaluate_driver_rankings`), per-driver renormalization, and active-only `fleet_minmax` normalization.
   - [src/samsara_csv.py](../src/samsara_csv.py) — Header-based CSV 1/2/3 parsing, PT window filtering, identity classification, and shift diffing (strips address columns; never persists raw CSV bytes).
   - [src/scorecard_export.py](../src/scorecard_export.py) — Strictly allowlisted Employee 1-on-1 projection and self-contained HTML5 `@media print` renderer.

2. **Lower Shared Store Seam** *(zero `streamlit`, zero `src/ranking_*` or `src/performance_*`)*:
   - [src/schedule_ledger_store.py](../src/schedule_ledger_store.py) — Lives below both `src/ranking_store.py` and `src/performance_store.py`, providing same-session schedule metadata decoding and attendance ledger loaders without circular imports. Never commits or rolls back a caller-owned `AsyncSession`.

3. **Flush-Only Store & Transactional Service Layer** *(zero `streamlit`)*:
   - Stores (`src/performance_store.py`, `src/samsara_import_store.py`, `src/ranking_store.py`, [src/ranking_history_store.py](../src/ranking_history_store.py)): `*_in_session` helpers execute `flush()` only; callers/services own transaction boundaries.
   - Services (`src/performance_service.py`, [src/samsara_preview.py](../src/samsara_preview.py), `src/samsara_import_service.py`, [src/samsara_reversal.py](../src/samsara_reversal.py), `src/scorecard_comparison.py`): Enforce `require_explicit_manager(auth_context)` before any SQL, acquire canonical `D-008` locks, and commit/rollback atomically.

4. **Presentation Layer** *(UI -> Service boundary)*:
   - [src/ui/performance_tab.py](../src/ui/performance_tab.py) routes Tab 9 (`📈 Performance & Rankings`) across its 5 Manager-only sub-views (`Hub Overview`, `Driver Scorecards`, `Performance Exceptions`, `Samsara Imports & History`, `Performance & Ranking Config`), consuming one-shot navigation targets before widget instantiation.
   - The 6 new scorecard child views (`src/ui/performance_overview_view.py`, `src/ui/driver_scorecard_view.py`, `src/ui/scorecard_coaching.py`, `src/ui/performance_exceptions_view.py`, `src/ui/samsara_import_view.py`, `src/ui/samsara_import_history.py`) have zero `sqlalchemy`, `src.database`, `src.performance_store`, or `src.samsara_import_store` imports (using `src.history_store.run_async` only for async dispatch). The pre-existing `D-013` `src/ui/rankings_tab.py` never constructs raw SQLAlchemy sessions, and imports `src.ranking_store`, `src.ranking_history_store`, `SQLAlchemyError`, and `DatabaseConfigurationError` alongside `src.scorecard_comparison`.

---

## 2. Exact Formulas, Normalization & Numerical Contracts

- **Canonical Window & Shift Clock Boundaries (`America/Los_Angeles`):**
  - Shifts are filtered inclusively by local PT `shift_date` (the day the shift began).
  - `ranking_policy_configs` enforces `ck_ranking_policy_shift_clock_order`: `morning_shift_start_time < shift_midpoint_cutoff_time < afternoon_shift_start_time` (defaults `06:00:00 < 12:00:00 < 14:30:00`).
- **Credited Drive (`src/performance_engine.py`):**
  - Each adjusted eligible shift's driving duration is capped at `driving_target_seconds` (`driving_target_minutes * 60`, default `390 min` = `23,400 s`):
    - `credited_avg_driving_seconds = sum(min(drive_s, target_s)) / eligible_n`
    - `credited_drive_score_pct = 100 * sum(min(drive_s, target_s)) / (eligible_n * target_s)`
- **Pooled Speeding & CSV 1 Bridge (`src/performance_engine.py`, `src/samsara_preview.py`):**
  - Authoritative shift-level (`EXACT_SHIFT`): `100 * total_speeding_seconds / total_speed_tracked_seconds` (never substitutes total driving duration).
  - If shift-level `speed_tracked_seconds` is missing or sums to `0`, `VALIDATED_CSV1_BRIDGE` is allowed **only** when a matching CSV 1 row is `VALIDATED` (exact PT window match, resolved identity, exact `total_shifts_worked`, and all checked durations/percentages within `±2 min` / `±0.02 pp`). Otherwise speeding is `Unavailable` (`Yellow` alert; acknowledgement never validates a mismatched CSV 1 or missing denominator).
- **Duty Completeness & Departure Delay:**
  - Incomplete duty (`duty_record_incomplete=True` or `on_duty_seconds is None`) excludes **only** that shift's `on_duty_seconds` from `avg_on_duty_seconds`, retaining driving, break, threshold counts, and speeding.
  - Departure delay (`First drive segment` vs scheduled start) is guarded to `[-90, +180]` minutes (`-5,400 s` to `+10,800 s`), is informational only, and never determines attendance `On-Time %`.
- **Ranking Integration (`src/ranking_engine.py`):**
  - `use_scorecard_ranking_inputs` defaults to `False` (Legacy mode).
  - Default scorecard parameters: `min_performance_shifts` (`min_n`) = `5`; weights = `50` Credited Drive (`credited_drive_score`), `30` On-Time (`on_time_pct`), `20` Pooled Speeding (`pooled_speeding_pct`), `0` Target Attainment (`target_attainment_pct`), `0` Short / Incomplete Shift Rate (`short_shift_rate_pct`).
  - `pooled_speeding_pct` uses active-only `fleet_minmax` (`lower_is_better`) before shift sorting: `< 2` eligible active drivers skips with `insufficient_comparative_peers`; `>= 2` tied values yields neutral `50.0` (`zero_spread`).
  - Unavailable or undersampled (`< min_n`) metrics are omitted per driver and remaining active weights are renormalized; if zero scorecard metrics qualify for a driver, the driver receives neutral **`50.0`** (`is_insufficient_data=True`).
- **104-Shift Acceptance Benchmark ([tests/fixtures/scorecards/expected.json](../tests/fixtures/scorecards/expected.json)):**
  - Window `2026-12-09`..`2026-12-22` (PT), `106` raw shifts → `2` excluded (`S105`, `S106`) → `104` accepted shifts (`2,272,200 s` = `631:10` total drive, `06:04` mean `n=104`; `07:09` mean on-duty `n=99` with `5` incomplete; `01:04` mean break `n=104`; thresholds `>=6h: 80`, `>=6h30: 51`, `>=7h: 10`, `<6h: 24`, `<4h: 9`; pooled speeding `8,880 s / 2,205,660 s = 0.40%`).

---

## 3. Privacy, RBAC & Print-Redaction Architecture

- **Fail-Closed Server RBAC (`src/auth.py`):** Every scorecard/Samsara/ranking service and UI entrypoint calls `require_explicit_manager(auth_context)` before any SQL query, failing closed for `None`, Unauthenticated, and Driver contexts.
- **Session-State Scrubbing (`src/auth.py`):** Both Manager logout and role downgrade purge all Manager-only prefixes:
  - `MANAGER_PERFORMANCE_SESSION_KEY_PREFIXES`: `perf_`, `_perf_`, `performance_`, `_performance_`, `samsara_`, `_samsara_`, `scorecard_`, `_scorecard_`, `coaching_`, `_coaching_`, `perf_exc_`, `_perf_exc_`.
  - `MANAGER_RANKING_SESSION_KEY_PREFIXES`: `ranking_`, `_ranking_`, plus quick-log and call-out stats prefixes (`_iboard_pending_attendance`, `_iboard_attendance_`, `quick_log_`, `_quick_log_`, `daily_quick_log_`, `qlog_`, `btn_qlog_`, `stats_daily_quick_log_`, `stats_log_`, `stats_sched_date_sel_`, `stats_cal_date_picker_`, `stats_van_override_`, `callout_stats_reclassify_`, `callout_stats_`).
- **Zero Address / Raw CSV Retention:** `First trip departed from (address)` and `Last trip arrived at (address)` are stripped during parsing; raw uploaded CSV bytes are never written to PostgreSQL.
- **Employee 1-on-1 Print Allowlist (`src/scorecard_export.py`):** `EmployeePrintScorecardDTO` projects only permitted fields for a single driver, strips/redacts other employees' names, emails, secrets, and raw exception `custom_reason` text, and renders HTML-escaped, self-contained `@media print` bytes (`render_employee_print_html_bytes`) with **zero** `<script>` tags, inline event handlers, or external network fetches (`@import`, `url()`, `http(s)://`, `javascript:`, `data:`).

---

## 4. Concurrency, Locking & Immutable Audit Architecture

- **Canonical `D-008` Lock Order:** Multi-table scorecard/ranking writes acquire `SystemConstraintParamsORM(1)` first before `ActiveScheduleMetadataORM` (`1..5`) and scorecard/snapshot tables.
- **Actor-Bound SHA-256 Fingerprints:**
  - `ImportPreviewResult.preview_fingerprint` binds uploaded file digests, PT window, identity/shift decisions, and actor; any change invalidates `Yellow` acknowledgement and blocks stale commits.
  - `ScorecardModeComparisonResult.comparison_fingerprint` binds the shadow comparison inputs and reviewing actor; stale activations raise `StaleActivationComparisonError` and reset UI consent.
- **Post-Commit Cache Epoch:** `get_samsara_import_cache_epoch()` is bumped strictly **after** successful commit or reversal so failed/rolled-back transactions never poison cached views.
- **Immutable Audit & Safe Batch Reversal:**
  - `ranking_snapshots` (`src/ranking_history_store.py`) is append-only (`CAUSE_SAMSARA_IMPORT`, `CAUSE_SAMSARA_REVERSAL`, `CAUSE_MODE_ACTIVATION`, `CAUSE_MODE_DEACTIVATION`, `CAUSE_POLICY_UPDATE`, etc.).
  - `performance_exception_audit_logs` records before/after JSON payloads for every exception mutation.
  - `src/samsara_reversal.py` evaluates transitive shift dependencies (`recommended_safe_order`) and reverses only the target batch's owned shift inserts/updates in reverse `sequence_no` order while preserving manual exceptions, coaching records, frozen reviews, saved mappings, and prior snapshots, appending one `CAUSE_SAMSARA_REVERSAL` snapshot in the same transaction.

---

## 5. Alembic `0005` Schema & Operator Recovery Runbook

- **Migration File:** [alembic/versions/0005_driver_performance_scorecards.py](../alembic/versions/0005_driver_performance_scorecards.py)
- **Revision IDs:** `revision = "0005_driver_scorecards"`, `down_revision = "0004_driver_rankings_and_excused"`
- **12 New Tables (zero FKs to `driver_profiles`, zero `ON DELETE CASCADE`):**
  1. `samsara_import_batches`
  2. `performance_archived_drivers`
  3. `samsara_driver_mappings`
  4. `samsara_shift_records`
  5. `samsara_shift_revisions`
  6. `samsara_driver_summaries`
  7. `samsara_hub_summaries`
  8. `performance_exceptions`
  9. `performance_exception_audit_logs`
  10. `driver_coaching_records`
  11. `performance_review_snapshots`
  12. `ranking_snapshots`
- **Altered Tables:**
  - `ranking_policy_configs`: +12 columns (`use_scorecard_ranking_inputs`, `driving_target_minutes`, `min_performance_shifts`, `morning_shift_start_time`, `afternoon_shift_start_time`, `shift_midpoint_cutoff_time`, `short_shift_display_minutes`, `scorecard_drive_weight`, `scorecard_on_time_weight`, `scorecard_speed_weight`, `scorecard_target_weight`, `scorecard_incomplete_weight`) and 9 `CheckConstraint`s (phased `NOT VALID` → `VALIDATE CONSTRAINT` on PostgreSQL).
  - `call_out_records`: +3 nullable timing columns (`scheduled_start_time`, `cancelled_at`, `notice_minutes`) + `ck_call_out_records_notice_minutes_non_neg`.
  - `tardiness_records`: +3 nullable timing columns (`scheduled_start_time`, `actual_arrival_time`, `minutes_late`) + `ck_tardiness_records_minutes_late_non_neg`.

### Operator Upgrade / Downgrade Commands
Always run Alembic against a **direct (non-`-pooler`)** PostgreSQL connection URL (Alembic enforces `lock_timeout = '5s'` and `statement_timeout = '30s'`):

```bash
# Forward upgrade to 0005_driver_scorecards
alembic upgrade head

# Schema-only rollback to 0004 (DBA/operator CLI only — NEVER run in UI)
# IMPORTANT: Take a verified database backup first; dropping 0005 tables discards all 0005 data.
alembic downgrade 0004_driver_rankings_and_excused
```

- **UI Mode Switch (`Performance & Ranking Config`):** Toggles `use_scorecard_ranking_inputs` (`False ↔ True`) with zero data loss.
- **UI Batch Reversal (`Samsara Imports & History`):** Reverses one committed import batch's owned shift changes while preserving manual exceptions, coaching, frozen reviews, mappings, and snapshots.
- **CLI Migration Downgrade (`0005 → 0004`):** Destructive schema rollback reserved strictly for DBA/operator recovery after a verified backup.
