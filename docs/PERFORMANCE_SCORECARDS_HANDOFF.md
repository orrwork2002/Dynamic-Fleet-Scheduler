# Planning Handoff — Driver Performance Scorecards, Samsara Imports & Ranking Integration

> **Purpose:** Self-contained design and architecture handoff produced from a completed discovery + `/grill-me` design interview on **2026-12-23**. Use this document in a fresh chat (with `/plan` or `micro-task-planner`) to build the wave-ordered implementation roadmap (`docs/ROADMAP.md`), invariants (`docs/INVARIANTS.md`), and `D-014` entry in `docs/DECISIONS.md` without re-interviewing the owner or re-discovering existing codebase seams.

---

## 1. Repository Baseline & Current State (Verified)

- **Target Repository:** `c:\Dynamic-Fleet-Scheduler-local\Dynamic-Fleet-Scheduler-local` *(do NOT edit `c:\Seattle-Hub-Scheduler-dev`, which is an older non-git copy)*.
- **Git Baseline:** `main` @ `9f24a9c` (`Merge branch 'feat/hierarchical-driver-ranking' into main`), clean working tree.
- **Recommended Feature Branch:** `feat/driver-performance-scorecards` (cut from `main`; archive current `docs/ROADMAP.md` and `docs/HANDOFF.md` into `docs/archive/` before replacing them for this milestone, matching prior `interactive-board` waves).
- **Alembic Baseline:** Head revision is `0004_driver_rankings_and_excused` (`alembic/versions/0004_driver_rankings_and_excused_attendance.py`). The new schema migration must be `0005_...` with `down_revision = "0004_driver_rankings_and_excused"`.
- **Toolchain & Dependencies (`pyproject.toml`):** Python `>=3.11` (CI runs Python 3.12 + Node 22 LTS); runtime deps: `ortools`, `streamlit`, `openpyxl`, `pandas`, `pydantic`, `sqlalchemy[asyncio]`, `asyncpg`, `greenlet`, `google-genai`, `python-dotenv`, `alembic`; dev deps: `pytest`, `pytest-asyncio`, `aiosqlite`, `ruff`, `mypy`. **No new dependencies required** (use stdlib + existing stack + self-contained `@media print` HTML for printable scorecards; zero external AI/analytics/paid APIs).
- **Required Reading Before Planning:**
  - `GEMINI.md`, `src/GEMINI.md`, `src/ui/GEMINI.md`, `tests/GEMINI.md`
  - `docs/DECISIONS.md` (`D-001`–`D-013`) and `docs/INVARIANTS.md`
  - `.agents/skills/safe-db-migration/SKILL.md`

---

## 2. Current Ranking & Attendance Behavior Snapshot (Pre-Change Baseline)

Documented per Section 1 requirement (*"Document the current ranking behavior before modifying it"*):

### 2.1 Existing Two-Stage Hierarchical Ranking (`src/ranking_engine.py`, `src/ranking_store.py`)
- **Stage 1 — Attendance Priority / Tier Gate:**
  - Lookback window: `lookback_days = 60` (configurable) strictly through `get_hub_today()` in `America/Los_Angeles` (`include_future_cycle_days = False`, `D-013d`).
  - `effective_scheduled = max(0, total_scheduled_shifts - excused_callouts)`.
  - `attendance_reliability_pct = clamp(0..100, 100 * (1 - (unexcused_callouts + tardy_weight * unexcused_tardies) / effective_scheduled))`, defaulting `tardy_weight = 0.5` (`100.0` when `effective_scheduled == 0`). Excused absences are excluded from both numerator and denominator; excused tardies incur zero penalty.
  - `on_time_pct = clamp(0..100, 100 * (1 - unexcused_tardies / max(0, effective_scheduled - unexcused_callouts)))`.
  - **Grace period:** `effective_scheduled < min_scheduled_shifts_for_tier2` (default `5`) → **Tier 1 (Grace)**.
  - **Tier 1 (`>= tier1_reliability_threshold`, default `95.0%`, presets `100%`/`95%`/`90%`):** Keeps `eff_min_wkly = base_min_wkly`, `eff_max_wkly = base_max_wkly`.
  - **Tier 2 (`< 95.0%` outside grace):** Linearly scales `eff_min_wkly` and `eff_max_wkly` down toward per-driver `hard_min_wkly` across `[tier2_floor_reliability_pct (70.0%), tier1_reliability_threshold (95.0%)]`.
- **Stage 2 — Within-Tier Performance Score (`0.0..100.0`):**
  - Default active weights (`get_default_ranking_metrics()`):
    - `50%` `shifts_finished_early` (custom manual/CSV stat, `lower_is_better`, `percent_0_100`)
    - `30%` `on_time_pct` (built-in, `higher_is_better`, `percent_0_100`)
    - `20%` `speed_percentage` (custom manual/CSV stat, `lower_is_better`, `fleet_minmax`)
  - Disabled/Excluded built-ins: `available_days_per_wk` (`weight=0.0, is_active=False`); `attendance_reliability_pct` (unconditionally excluded from Stage 2 because it governs Stage 1 Tier Gate + exact-score tie-breaking).
  - Current missing-value behavior: imputes missing custom values with the active fleet median; neutral `50.0` if zero spread or no active metrics; skips `fleet_minmax` metrics with `< 2` observed active drivers.
- **Per-Shift Ranking & Manual Overrides:**
  - Excludes inactive drivers (`status != "Active"`).
  - Ranks Morning and Afternoon rosters separately by: `(tier asc, -performance_score, -attendance_reliability_pct, driver_name.lower())`.
  - Manual overrides (`driver_rank_overrides`) pin `final_shift_rank` only (`D-013c`) without modifying `tier` or Tier 2 bounds.
- **CP-SAT Solver Integration (`src/mid_cycle_freeze.py`, `src/solver.py`):**
  - Effective activation: `config.use_rank_priority_mode and policy.enabled and bool(ranking_snapshots)`.
  - Staged lexicographic objective (`_solve_rank_priority_lexicographic`): Coverage (`-10_000_000`) > Weekend Rest (`-250_000`) > Tier 2 soft `eff_max_wkly` cap (`-180_000`, hard ceiling `max(base_max_wkly, locked_w)` per `D-013a`) > Hard Floor (`-80_000`) > Soft Min (`-35_000`) > Rank/Targets/Preferences (`D-013b`).
  - All 6 solver triggers (`state_persistence.py`, `schedule_manager.py`, `control_panel_tab.py` x2, `sidebar.py`, `draft_sandbox_tab.py`) already consume `dict[str, DriverRankingSnapshot]`. **Preserving `DriverRankingSnapshot`'s public contract keeps `src/solver.py` and `src/mid_cycle_freeze.py` 100% compatible with minimal/zero churn.**

### 2.2 Existing Attendance, Auth & UI Surfaces
- **DB tables (`src/database.py`):** `driver_profiles` (note `save_persistent_app_state()` executes `delete(DriverProfileORM)` on full roster saves — never add cascading FKs to `driver_profiles.name`), `assignment_records`, `active_schedule_metadata` (reserved singleton IDs `1..5`), `historical_cycle_records`, `swap_requests`, `call_out_records` (has `is_excused`, `incident_category` parity CHECK; lacks notice/arrival fields), `tardiness_records` (has `is_excused`, `incident_category` parity CHECK; lacks scheduled/actual arrival time and `minutes_late`), `app_security_settings`, `driver_pins`, `email_dispatch_logs`, `ranking_policy_configs`, `ranking_metric_definitions`, `driver_ranking_values`, `driver_rank_overrides`.
- **Auth & Privacy (`src/auth.py`, `D-001`–`D-003`):** 3-tier RBAC (`Unauthenticated`, `Driver` with shared passcode + personal PIN, `Dispatch Manager` with allowlisted email + PIN). Logout & role-downgrade session scrub lives in `src/auth.py` (`MANAGER_RANKING_SESSION_KEYS`, `MANAGER_RANKING_SESSION_KEY_PREFIXES`, `purge_manager_only_session_keys`) and `src/schedule_manager.py` (`_clear_manager_only_session_state`).
- **Existing Manager Tabs (`app.py`, 9 tabs):** Control Panel, Draft Sandbox, 7-Vehicle Master Schedule, Individual Driver Schedules, Driver Availability & Custom Rules, Past Schedules & Priority Boosts, Shift Swap & Time-Off Portal, Call-Out & Reliability Stats, Driver Rankings & Priority.
- **Hub Timezone & Shift Windows (`src/models.py`):** `HUB_TIMEZONE = "America/Los_Angeles"`; `SHIFT_TIME_WINDOWS = {"Morning": ("060000", "150000", "6:00 AM – 3:00 PM"), "Afternoon": ("143000", "233000", "2:30 PM – 11:30 PM")}`.

---

## 3. Owner-Confirmed Design Decisions (Proposed `D-014` Suite)

All branches below were explicitly reviewed and confirmed by the owner on **2026-12-23**:

### `D-014a` — Navigation & Low-Friction UX (2-Click Scorecard Access)
- **Consolidate `🏆 Driver Rankings & Priority` into a single Manager-only `📈 Performance & Rankings` top-level tab** (keeps Manager Mode at 9 tabs instead of bloating to 10) containing 5 structured sub-views:
  1. **Hub Overview** (sortable, searchable, filterable fleet comparison, period-over-period deltas, hub averages, trends, latest data coverage date, stale/incomplete data warning banner)
  2. **Driver Scorecards** (fast driver lookup, full Attendance/Productivity/Safety/History/Coaching drill-downs, Raw vs. Adjusted comparison, 1-click review snapshot, printable 1-on-1 scorecard)
  3. **Performance Exceptions** (fast entry workflow, unified view over attendance + operational exceptions, metric-specific eligibility controls, audit history)
  4. **Samsara Imports & History** (multi-CSV drag-and-drop uploader, header-based detection, driver mapping resolution, diff & reconciliation preview, ranking-change preview, transactional commit, import history & safe rollback)
  5. **Performance & Ranking Config** (Two-Tier attendance policy, shift start defaults, driving target, minimum sample sizes, Stage 2 weights, legacy vs. scorecard-backed ranking activation toggle + side-by-side comparison, manual rank overrides, legacy custom stats fallback)
- **Keep `📊 Call-Out & Reliability Stats` intact** for Daily Quick-Log and existing attendance workflows, linking bidirectionally between it and `📈 Performance & Rankings`.
- **2-Click Scorecard Shortcuts:** Add direct "View Scorecard" navigation shortcuts (using session-state deep-link target driver + sub-view state) from Individual Driver Schedules, Master Board / Roster, Availability Rules, and Hub Overview so a manager can open any driver's scorecard in ≤ 2 clicks during a 1-on-1.

### `D-014b` — Privacy & Access Control (`D-003` Extension — Strictly Manager-Only)
- **Owner confirmed strictly Manager-only access** (explicitly rejected Driver self-service access to scorecards).
- Every performance dashboard, scorecard, Samsara import, driver mapping, exception, coaching record, review snapshot, ranking snapshot, and printable 1-on-1 scorecard service/endpoint MUST enforce fail-closed `require_manager(auth_context)` on the server side (`None`, Unauthenticated, and Driver callers all raise `AuthorizationError`).
- Driver View remains strictly schedules and shift-swap/PTO workflows (`app.py`, `individual_schedule.py`, `swap_portal_tab.py`, `.ics` exports, and open-shift emails never expose performance data, rankings, exceptions, or coaching notes).
- `CallOutRecordResponse` for non-Managers continues to redact `isExcused`, `incidentCategory`, and any new internal notice/exception metadata to `None`.
- Register all new performance/Samsara/scorecard/exception/coaching widget & state key prefixes (e.g., `perf_`, `_perf_`, `samsara_`, `scorecard_`, `coaching_`, `perf_exc_`) in `src/auth.py` so Manager logout and role downgrade scrub 100% of performance session state.

### `D-014c` — Hierarchical Ranking Integration & Safe Activation Control
- **Stage 1 (Attendance Priority) remains the deciding factor on shift allocation:** Tier 1 strictly outranks Tier 2; Tier 2 weekly bounds still scale linearly toward `hard_min_wkly`; attendance reliability remains the tie-breaker within a tier; CP-SAT coverage/weekend-rest/soft-cap/hard-floor hierarchy (`D-013a`–`D-013d`) is preserved intact.
- **Safe Cutover / Activation Flag:** Add an explicit persisted activation flag on `ranking_policy_configs` (e.g., `use_scorecard_ranking_inputs: bool = False` by default). Until an authorized Manager reviews the side-by-side comparison (Legacy Manual/CSV vs. Scorecard-Backed) and explicitly activates it, **existing production ranking behavior stays 100% unchanged**. Never retroactively modify published schedules; preserve manual rank overrides (`driver_rank_overrides`) and existing manual schedule edits.
- **Stage 2 Within-Tier Default Metric Configuration (when Scorecard-Backed mode is activated — all weights/targets configurable):**
  - **50% — Capped Average Driving Duration per Eligible Shift** *(owner explicitly chose avg drive time as the primary within-tier factor)*:
    - **Per-shift cap rule:** Each eligible shift's credited driving duration is capped at the configurable driving target (default **`6:30` / 390 minutes**) *before* averaging across eligible shifts, then scored as `% of target` (`0..100`: `100 * mean(min(drive_sec, target_sec)) / target_sec`).
    - Why per-shift cap: prevents rewarding over-driving or skipped breaks AND prevents a 7:15 shift from masking a 5:15 short shift. Raw uncapped average drive duration is always displayed on scorecards and dashboards alongside the capped/adjusted value.
  - **30% — On-Time Arrival %** (`higher_is_better`, `percent_0_100`), fed from verified attendance & tardiness/exception records (excluding excused absences/tardies).
  - **20% — Verified Pooled Speeding %** (`lower_is_better`, `fleet_minmax` comparative ranking within fleet), fed from Samsara pooled speeding % per `D-014d`.
  - **Optional `0%`-default configurable metrics** (avoiding double-counting unless a manager intentionally adjusts weights):
    - `driving_target_attainment_pct` (% of eligible shifts meeting configurable driving target, default `6:30`)
    - `incomplete_shift_rate_pct` (configurable operational short/incomplete shift rate, lower-is-better)
  - **Availability stays permanently excluded** from performance ranking (`available_days_per_wk` stays `0%` / inactive and is never reintroduced as a performance metric).
  - **Evaluation Window:** Configurable ranking evaluation window (default matching existing `lookback_days = 60`, configurable to 14/30/60/90 or custom).

### `D-014d` — Pooled Speeding % Denominator Integrity & Missing Data / Minimum Sample Sizes
- **Exact Pooled Speeding % Formula:** `total_speeding_seconds / total_speed_tracked_seconds * 100`.
- **Three-tier Speeding Provenance Rule (never silently substitute total driving duration):**
  1. **Exact (Shift-Level):** When imported CSV 2 shift records include the optional `speed_tracked_duration` column for all eligible shifts in the window, calculate exact pooled speeding % directly from shift rows. *(Also build `Speed-tracked driving duration (HH:MM)` into the standardized reusable Samsara AI export prompt in Section 11 so future exports provide exact shift-level denominators automatically.)*
  2. **Validated Summary Bridge (CSV 1):** When CSV 2 lacks `speed_tracked_duration`, use the reconciled CSV 1 driver summary's `Avg speeding percentage (pooled)` **strictly when** the selected evaluation/ranking window matches an imported & reconciled CSV 1 reporting window, explicitly badged `"Validated Summary (CSV 1)"` with import batch provenance.
  3. **Unavailable on Unmatched Custom Windows:** For arbitrary date ranges lacking exact speed-tracked denominators, show exact **Total Speeding Duration** and `"Exact Pooled % Unavailable (speed-tracked denominator missing)"` (with an optional clearly labeled *"Estimated vs. Total Drive Time (approx.)"* helper on scorecards only — **NEVER** treated as exact or fed into rankings as verified).
- **Missing Data & Minimum Sample Sizes (`min_performance_shifts`, configurable, e.g., default `5`):**
  - If a driver lacks the minimum sample size or verified data for one or more Stage 2 metrics (e.g., new driver with 2 shifts, or speeding unavailable for a custom window), **re-normalize the remaining Stage 2 weights across that driver's eligible metrics** so missing data neither helps nor hurts them, and badge the skipped metric (`"Insufficient Data (n < min)"` or `"Unavailable"`) in the breakdown.
  - If **zero** Stage 2 metrics meet minimum sample size for a driver, assign a transparent **Neutral `50.0`** Performance Score with an explicit `"Insufficient Performance Data"` badge — never silently treat missing data as `0%` (poor performance) or `100%` (perfect safety).

### `D-014e` — Missing Samsara Duty Logs vs. Short / Incomplete Operational Shifts
- **Clean two-concept separation (zero telemetry inference, zero double-counting, zero forced import admin):**
  1. **Incomplete Duty / Telemetry Record (`duty_record_incomplete`):** Set when `Total on-duty duration` (or `On-duty start time` / `Off-duty time`) is missing/blank or flagged in Samsara `Data notes`. Excludes that shift **only** from `Avg on-duty duration` (reproducing `n=99` out of `104` in the Seattle fixture), keeps it in `Avg drive time` (`n=104`), displays a subtle `"Duty log incomplete"` tag + data note, and incurs **zero ranking penalty** and zero forced manager action.
  2. **Short / Incomplete Operational Shifts:**
     - Unexcused short shifts naturally lower **Avg Driving Duration** (no redundant separate penalty by default).
     - Legitimate interruptions (vehicle failure, weather, mandatory meeting, training, management-directed stop, safety/fatigue early return) are logged as **Excused Manual Exceptions** which exclude that shift from **Adjusted Avg Drive Time** (and Adjusted Target %), while **Raw** metrics stay visible side-by-side.
     - On the scorecard, the **"Incomplete / Short Shifts & Explanations"** section lists (a) all shifts with a logged exception + reason/status and (b) unexplained shifts `< 6:00` with a **1-click "Add Reason / Excuse"** action — zero forced review/blocking during CSV imports.
     - Productivity KPIs report exact counts for `>= 6:00`, `>= 6:30` (configurable target), `>= 7:00`, `< 6:00`, and `< 4:00`. Operational incomplete-shift threshold/config stays editable in **Performance & Ranking Config**.

### `D-014f` — Morning/Afternoon Filtering & Configurable Scheduled Start Times
- **Keep it simple (avoid fragile schedule-DB cross-matching complexity):**
  - Expose **configurable hub default shift start times** in Performance & Ranking Config (defaulting to existing `src/models.py` values: **Morning `06:00` PT**, **Afternoon `14:30` PT**).
  - **Hub Overview & Leaderboard Morning/Afternoon filter:** Filter drivers by their existing roster `DriverProfile.shift_type` (`Morning` / `Afternoon`). For archived Samsara-only drivers without an active roster row, classify using a simple configurable midpoint cutoff (`start_time_pt < 12:00` → Morning, `>= 12:00` → Afternoon).
  - **Average Departure Delay relative to Scheduled Shift Start:** Compare CSV 2's `Garage departure time` directly against the configured shift start time (`06:00` for Morning / `14:30` for Afternoon, determined by the shift's actual start time vs. the noon cutoff so cross-shift pickups or past shift switches never produce bogus +8h delays). Apply an **outlier / secondary-segment guard**: include only the first shift in that Morning/Afternoon window on that date whose departure falls within `-90 min` to `+180 min` of the configured start; label secondary same-day segments or extreme off-hour runs as `N/A` so they never skew the average.
  - Label garage departure/return clearly as **first / last drive segment** (not verified physical garage gate crossings). Departure delay is strictly a productivity indicator and **never** infers tardiness or feeds rankings.

### `D-014g` — Manual Exceptions & Attendance Unification
- **Additive extension of existing attendance tables (single source of truth, zero double-entry):**
  - `call_out_records`: add nullable `scheduled_start_time` (or `TIMESTAMPTZ`/local time string), `cancelled_at` (`TIMESTAMPTZ`), `notice_minutes` (`INTEGER`, `>= 0`). Preserves all existing Live Master Board quick-log & Daily Quick-Log flows; Driver `CallOutRecordResponse` redacts these to `None`.
  - `tardiness_records`: add nullable `scheduled_start_time`, `actual_arrival_time`, `minutes_late` (`INTEGER`, `>= 0`) so scorecards can show exact scheduled & actual arrival times, minutes late per occurrence, and total & average tardiness. Update Quick-Log & Attendance UI optionally to capture arrival time / minutes late without making it mandatory for quick logging.
- **New normalized `performance_exceptions` + `performance_exception_audit_logs` tables** (zero cascading FK to `driver_profiles.name`):
  - Exception categories: `tardiness`, `absence`, `late_cancellation`, `early_departure`, `incomplete_shift`, `vehicle_failure`, `weather_interruption`, `mandatory_meeting`, `training`, `management_directed`, `safety_fatigue_return`, and configurable `other` (`custom_reason_label`).
  - Fields: canonical driver identifier/name, optional linked scheduled shift `(calendar_date, vehicle, shift_key)` and/or optional FK to `samsara_shift_records.id`, `shift_date`, `occurred_at` (exact timestamp/time), `duration_minutes`, `category`, `custom_reason`, `notes`, `is_excused`, **metric-specific ranking eligibility flags** (`exclude_from_attendance`, `exclude_from_punctuality`, `exclude_from_drive_time`, `exclude_from_target_rate`, `exclude_from_incomplete_rate`), `created_by`, `updated_by`, timestamps, soft-delete/active flag.
  - **Safety & Fairness Defaults:** `vehicle_failure`, `weather_interruption`, `mandatory_meeting`, `training`, `management_directed`, and `safety_fatigue_return` default to `is_excused = True` and exclude the shift from drive-time/target/incomplete/attendance penalties (manager-editable per record).
  - **Audit History:** Every create/update/reclassify/delete appends an immutable row to `performance_exception_audit_logs` (`actor`, `action`, `before_json`, `after_json`, `created_at`).
  - **Raw vs. Adjusted Transparency:** Calculation engine always computes and returns **both** `raw` and `adjusted` metrics plus the exact list of applied exceptions explaining every delta.
  - **Cancellation History:** Reuse `call_out_records` (with `notice_minutes`) + `swap_requests` (`request_kind='time_off'` / `'giveaway'`) + `late_cancellation` exceptions for scorecard cancellation history.

### `D-014h` — Samsara Bulk CSV Importer & Driver Identity Resolution
- **Multi-file Drag-and-Drop & Header-Based Detection:** Accept 1..N CSV files in a single dropzone; identify CSV 1 (Driver Summary), CSV 2 (Individual Shift Records), and CSV 3 (Hub Summary) strictly by normalized header signatures (never filename), supporting reordered columns, UTF-8 BOM, and optional future columns (`samsara_driver_id`, `samsara_shift_id`, `speed_tracked_duration`, second-resolution `HH:MM:SS`, full ISO timezone-aware timestamps).
- **Primary Source & Cross-Checks:** CSV 2 is the authoritative shift-level source; CSV 1 and CSV 3 are optional independent cross-check files (and CSV 1 supplies the validated pooled speeding % bridge per `D-014d`).
- **Street Address Exclusion:** Explicitly drop/ignore `First trip departed from (address)` and `Last trip arrived at (address)` at parse time — **never persist street addresses** in PostgreSQL or logs.
- **Driver Identity Matching & Archived Performance-Only Drivers:**
  - Persist confirmed mappings in `samsara_driver_mappings` (preferring `samsara_driver_id` when present, else normalized Samsara driver name -> canonical scheduler driver name or archived performance-only flag).
  - Auto-match unambiguous saved mappings, stable IDs, exact canonical names, and existing `DRIVER_NAME_ALIASES`.
  - **Never silently resolve ambiguous matches** (block commit until manager chooses explicitly in preview).
  - **Never automatically create active drivers** in `driver_profiles` from Samsara imports.
  - For unmatched/deactivated Samsara drivers in preview, provide **3 explicit actions**: (1) **Map to existing scheduler driver** (saved permanently to `samsara_driver_mappings`), (2) **Import as Archived / Inactive performance-only** (persisted in `performance_archived_drivers` or mapping flag so Hub CSV 3 totals reconcile 100% and inactive drivers remain filterable on the dashboard without ever entering the active scheduling roster), or (3) **Skip / Ignore** (defaulting 0-shift deactivated CSV 1 rows to Skip).
- **Idempotency, Overlapping Windows, Corrections & Rollback:**
  - Store each import in `samsara_import_batches` (status `preview`/`committed`/`rolled_back`, SHA-256 content hashes, window start/end, filenames, reconciliation JSON, actor, timestamps) and shift rows in `samsara_shift_records` with provenance (`source_import_batch_id`, `last_updated_batch_id`, `natural_shift_key` handling multiple shifts per driver per day, `samsara_shift_id` when present) plus `samsara_shift_revisions` (or previous-state snapshots) so rolling back an import restores prior modified shift values AND removes newly inserted rows without touching manual exceptions, coaching records, or manager classifications!
  - Detect exact duplicate files/batches and duplicate/overlapping shift rows; diff modified historical records in preview before commit; show CSV 1 / CSV 3 reconciliation discrepancies and potential ranking-change preview before commit.
  - **3-Tier Preview Deviation UX (Actionable Feedback Before Commit):**
    - **Red — Fix Required (Commit Blocked):** Unrecognized/missing required headers, corrupt/unparseable rows (shows exact row number + field), unresolved ambiguous driver matches, or unmapped shift-bearing drivers with no chosen action (`Map` / `Archived` / `Skip`).
    - **Yellow — Review & Acknowledge (Allowed With Explicit Confirm):** Modified historical shifts (Before → After diff), material CSV 1 / CSV 3 reconciliation mismatches beyond rounding tolerance (shows Expected vs. Computed vs. Delta; CSV 2 always wins, and unreconciled CSV 1 rows are NOT marked validated for pooled speeding %), or missing speed-tracked denominators.
    - **Green / Blue — Handled Automatically (No Action Needed):** Reordered columns, extra future optional columns, exact duplicate/unchanged overlapping shifts skipped idempotently, minor `±1–2 min` / `±0.02%` rounding drift, blank on/off-duty timestamps (`Duty log incomplete`, excluded from `Avg On-Duty` only), and zero-shift deactivated CSV 1 rows defaulted to Skip.
  - **Untrusted Input Hardening:** Enforce max file size & row limits, strict UTF-8 / malformed-row validation, CSV formula injection neutralization on all exported/rendered text (reusing `sanitize_csv_text_cell`), `html.escape()` on all HTML rendering, zero `eval`/unsafe loaders.

### `D-014i` — Coaching Records, Snapshots & Printable 1-on-1 Scorecard
- **Coaching (`driver_coaching_records`):** Dated records (`coaching_date`, `driver_name`, `agreed_objectives` [employee-facing], `manager_notes` [strictly confidential, Manager-only], `follow_up_date`, `completion_status` in `Open`/`In Progress`/`Completed`, `created_by`, `updated_by`, timestamps).
- **Historical Snapshots:**
  - `ranking_snapshots`: automatically persisted on every committed Samsara import and every ranking config change/activation (stores exact policy, metric weights, evaluation window, input summary JSON, and per-driver computed/final ranks + scores + contributions for full auditability).
  - `performance_review_snapshots`: 1-click **"Save Performance Review Snapshot"** on any driver's scorecard (and optional attach when creating a coaching record) freezing point-in-time scorecard KPIs for historical 1-on-1 comparison.
- **Printable Employee-Facing 1-on-1 Scorecard:**
  - Self-contained HTML document with clean light-theme `@media print` executive CSS (inline preview + 1-click download/print-to-PDF via browser, **zero new Python dependencies**).
  - **Strict Redaction Contract (server-enforced + automated tests):** MUST exclude `manager_notes`, other employees' names/identifiable info (anonymized hub averages only), and all internal scheduling rankings/tiers/effective weekly bounds/hard floors. Includes Attendance & Punctuality, Productivity (Raw & Adjusted where applicable), Safety, Chronological Shift History, Agreed Improvement Objectives & Follow-Up Dates, and a 1-on-1 review sign-off block.

---

## 4. Exact Samsara CSV Schemas & Synthetic Reconciliation Fixture (Target Acceptance)

### 4.1 Exact Input CSV Headers
- **CSV 1 — Driver Summary (optional cross-check + validated speeding bridge):**
  `Driver name,Driver status,Total shifts worked,Total drive time (HH:MM),Avg drive time per shift (HH:MM),Avg on-duty time per shift (HH:MM),Avg garage departure time,Avg garage return time,Avg total break time per shift (HH:MM),Avg speeding percentage (pooled),Total speeding duration (HH:MM),Shifts with >=6:00 driving,% shifts meeting 6:30 target,Shifts with <6:00 driving,Shifts with <4:00 driving,Data notes`
- **CSV 2 — Individual Shift Records (primary shift-level source):**
  `Driver name,"Shift date (PT, date shift began)",On-duty start time,Garage departure time (first drive segment start),Garage return time (last drive segment end),Off-duty time,Total driving duration (HH:MM),Total on-duty duration (HH:MM),Total break duration (HH:MM),Total speeding duration (HH:MM),Speeding percentage,6h30m driving target achieved,First trip departed from (address),Last trip arrived at (address),Data notes`
- **CSV 3 — Hub Summary (optional cross-check):**
  `Metric,Value,Basis / note`
- **Supported Future Optional Columns (never required):**
  - Unique Samsara driver ID (e.g., `Samsara driver ID`, `Driver ID`)
  - Unique shift ID (e.g., `Shift ID`, `Samsara shift ID`)
  - Speed-tracked driving duration (e.g., `Speed-tracked driving duration (HH:MM)`, `Applicable driving duration for speeding % (HH:MM)`)
  - Second-resolution durations (`HH:MM:SS`)
  - Full timezone-aware shift timestamps (ISO-8601 with offset / `America/Los_Angeles`)

### 4.2 Mandatory Synthetic Reconciliation Fixture (Exact Expected Values)
Automated tests MUST include a deterministic synthetic dataset covering Dec 9–22 (plus boundary Dec 8 / Dec 23 shifts excluded from the window, and 38 tagged drivers incl. 14 deactivated) reproducing:
- **18** drivers with activity (out of **38** tagged incl. **14** deactivated)
- **104** shifts in window
- **631:10** total driving (`37,870 min` / `2,272,200 s`; avg **`06:04`**, `n=104`)
- **`07:09`** avg on-duty (`n=99`, excluding **5** shifts with incomplete on/off-duty record)
- **`01:04`** avg break (`n=104`)
- **80** shifts `>= 6:00` (`76.92%`)
- **51** shifts meeting `6:30` target (`49.04%`)
- **10** shifts meeting `7:00` target (`9.62%`)
- **24** shifts `< 6:00` (`23.08%`)
- **9** shifts `< 4:00` (`8.65%`)
- **02:28** total speeding (`8,880 s`) / **612:41** speed-tracked duration (`2,205,660 s`) = **`0.40%`** pooled speeding

---

## 5. Proposed Clean Module Boundaries & Seams to Respect

Follow `AGENTS.md` §2 and `src/GEMINI.md` — keep new modules cohesive, pure-Python where possible (**zero new `import streamlit` inside `src/`**), and avoid bloating existing god files (`src/database.py`, `src/ranking_engine.py`, `src/ranking_store.py`, `src/ui/rankings_tab.py`):

### New Pure-Python Domain & Engine Modules (Zero `streamlit`, Zero DB)
1. **`src/performance_models.py`** — Typed dataclasses / Pydantic schemas for Samsara shifts, import batches, driver mappings, performance exceptions, coaching records, review snapshots, scorecard metrics (Raw & Adjusted), hub overview rows, and period comparisons.
2. **`src/samsara_csv.py`** — Header-signature CSV auto-detector, untrusted-input validator, `HH:MM`/`HH:MM:SS` (>24h) & Pacific/DST/overnight timestamp parser, street-address stripper, CSV 1 / CSV 2 / CSV 3 parsers, driver-matching classifier, diff/reconciliation engine, and safe CSV export helpers.
3. **`src/performance_engine.py`** — Centralized, deterministic calculation engine shared by Hub Overview, Scorecards, and Rankings: integer-second duration math, never averaging averages, eligible denominators (`n=99` vs `n=104`), exact vs. CSV-1-validated vs. unavailable pooled speeding %, configurable driving target & capped per-shift avg drive time, Raw vs. Adjusted metric calculations with exception provenance, departure-delay sanity guard, period-over-period comparisons, and stale/incomplete data coverage indicators.
4. **`src/scorecard_export.py`** — Server-side employee-facing redaction mapper + self-contained `@media print` HTML generator (`html.escape()` on all text, strict exclusion of `manager_notes`, rankings/tiers, and other drivers' info).

### New Async Persistence & Service Modules (Zero `streamlit`, Explicit `auth_context`)
5. **`src/performance_store.py`** — Fail-closed Manager-only SQLAlchemy 2.0 async persistence for `samsara_import_batches`, `samsara_driver_mappings`, `performance_archived_drivers`, `samsara_shift_records`, `samsara_shift_revisions`, `samsara_driver_summaries`, `samsara_hub_summaries`, `performance_exceptions`, `performance_exception_audit_logs`, `driver_coaching_records`, `performance_review_snapshots`, and `ranking_snapshots`. Includes transactional idempotent commit, safe rollback preserving manual edits, and `_bg_loop`-safe loaders for ranking evaluation.
6. **`src/performance_service.py`** — Orchestration layer joining schedule blocks, `call_out_records`, `tardiness_records`, `swap_requests`, `samsara_shift_records`, `performance_exceptions`, and `driver_coaching_records` into Hub Overview, Individual Scorecards, drill-down shift histories, and scorecard-backed ranking inputs.

### Database & Migration Seams
7. **`src/database.py` + `alembic/versions/0005_driver_performance_scorecards.py`** — Deltas-only reversible migration (`down_revision="0004_driver_rankings_and_excused"`), PG `SET lock_timeout = '5s'` / `SET statement_timeout = '30s'`, `NOT VALID` + `VALIDATE CONSTRAINT`, idempotent pre-created table checks (matching `0004` hardening commits `3c93f98` / `ebcfd05`), **ZERO cascading FKs to `driver_profiles.name`**, and verified `upgrade -> downgrade -> upgrade` on SQLite + offline PG SQL.
   - Additive columns on `ranking_policy_configs`: `use_scorecard_ranking_inputs` (`DEFAULT false`), `driving_target_minutes` (`DEFAULT 390`), `min_performance_shifts` (`DEFAULT 5`), `morning_shift_start_time` (`DEFAULT '06:00'`), `afternoon_shift_start_time` (`DEFAULT '14:30'`), `shift_midpoint_cutoff_time` (`DEFAULT '12:00'`), `short_shift_display_minutes` (`DEFAULT 360`).
   - Additive nullable columns on `call_out_records` (`scheduled_start_time`, `cancelled_at`, `notice_minutes`) and `tardiness_records` (`scheduled_start_time`, `actual_arrival_time`, `minutes_late`).

### Ranking Integration Seam
8. **`src/ranking_engine.py` & `src/ranking_store.py`** — Extend `RankingPolicyConfig` and `evaluate_driver_rankings()` cleanly to support scorecard-backed metrics + per-driver eligible-weight re-normalization (Neutral `50.0` when zero metrics qualify) + side-by-side legacy vs. scorecard comparison preview while keeping `use_scorecard_ranking_inputs=False` default and preserving 100% existing `DriverRankingSnapshot` compatibility for `src/mid_cycle_freeze.py` and `src/solver.py`.

### Modular Streamlit UI Layer (`src/ui/`)
9. Split the new `📈 Performance & Rankings` tab cleanly by sub-view instead of creating another 2,000-line monolith:
   - `src/ui/performance_tab.py` — Sub-view router, deep-link target handling, Manager-only guard, degraded-DB banner.
   - `src/ui/performance_overview_view.py` — Hub Overview (filters, date presets, previous-period comparison, hub averages, trends, coverage/stale alerts, 1-click jump to driver scorecard).
   - `src/ui/driver_scorecard_view.py` — Individual Driver Scorecard (Attendance, Productivity, Safety, History, Coaching, drill-downs, Raw vs. Adjusted, 1-click "Add Reason / Excuse" on `< 6:00` shifts, 1-click Review Snapshot, Printable 1-on-1 HTML preview & download).
   - `src/ui/samsara_import_view.py` — Drag-and-drop multi-CSV uploader, driver mapping resolution, diff/reconciliation/ranking-change preview, commit, history & safe rollback.
   - `src/ui/performance_exceptions_view.py` — Fast exception entry, unified attendance+exception table, metric exclusion toggles, audit log viewer.
   - `src/ui/rankings_tab.py` — Embedded as the 5th sub-view (**Performance & Ranking Config**), adding scorecard-ranking activation toggle, shadow comparison table, shift start / driving target / min-sample controls, and ranking snapshot history.
   - **Small targeted edits to existing tabs:** `app.py` (rename tab 9 to `📈 Performance & Rankings`, route to `performance_tab.py`), `src/ui/individual_schedule.py` / `src/ui/availability_rules_tab.py` / `src/ui/master_board.py` (Manager-only 1-click "Open Scorecard" shortcut), `src/ui/callout_stats_tab.py` & `src/ui/board_dialogs.py` (optional arrival time / minutes late / cancellation notice inputs + cross-link to Performance), `src/auth.py` (logout purge prefixes).

### Critical Repo Invariants & Gotchas to Keep in the Roadmap
- **Roster Reload Safety:** `src/history_store.py` runs `delete(DriverProfileORM)` on full roster saves. NEVER attach a cascading FK from any performance/import/exception/coaching/snapshot table to `driver_profiles.name`.
- **Canonical Lock Ordering (`D-008`):** `SystemConstraintParamsORM(1)` first, then `ActiveScheduleMetadataORM` ascending `1 -> 2 -> 3 -> 4 -> 5`.
- **`_bg_loop` Thread Isolation:** Never touch `st.session_state` or call nested `run_async()` inside `async def` coroutines. Pass explicit `auth_context` everywhere.
- **Format-Debt Prep Commits (`AGENTS.md` §5.2):** Land mechanical `ruff format` prep commits before behavioral commits whenever touching unformatted legacy files.
- **Verification & Independent Review:** Cover all 21 required test scenarios in Section 10 + the exact 104-shift synthetic reconciliation fixture + full RBAC allowed/denied tests per role + printable scorecard redaction assertions + Stage 2 verification (`run_checks.py --full-suite --security --format-check`, `pytest`, `ruff`, `mypy`) + blind adversarial code review before completion.

---

## 6. Section 11 Completion Deliverables Checklist

Ensure the final roadmap includes explicit tasks for:
1. Reversible Alembic `0005` migration + documented rollback strategy.
2. Updated `docs/DECISIONS.md` (`D-014`), `README.md`, and architecture docs.
3. **Standardized reusable Samsara AI export prompt** (matching CSV 1, CSV 2 with optional `Speed-tracked driving duration (HH:MM)` + `Samsara driver ID` + `Shift ID`, and CSV 3) saved in docs (e.g., `docs/SAMSARA_AI_EXPORT_PROMPT.md`) and accessible directly from the Samsara Imports UI tab for 1-click copy.
4. **Concise Manager-Facing Usage Guide** (covering the < 2-minute weekly update workflow, mapping drivers, handling exceptions, running 1-on-1s, and previewing/activating scorecard rankings).
5. **Exact Ranking Formulas & Configuration Documentation** (Stage 1 Attendance Tier Gate, Stage 2 Capped Avg Drive Time / On-Time / Pooled Speeding, weight re-normalization, missing-data/sample-size rules, and CP-SAT preservation).
6. Verification evidence, outstanding limitations (e.g., live Neon PG migration round-trip if not run in CI), and a clear summary of changes to existing behavior.
7. **Safety Hold:** Do NOT deploy to production, modify live employee records, or activate `use_scorecard_ranking_inputs=True` by default during development.
