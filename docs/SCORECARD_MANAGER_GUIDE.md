# Driver Performance Scorecards — Dispatch Manager Guide

This guide explains how Dispatch Managers operate the **Driver Performance Scorecards**, **Samsara CSV Imports**, **Performance Exceptions**, **Coaching & 1-on-1 Handouts**, and **Ranking Mode Integration** features in Dynamic Fleet Scheduler.

> [!NOTE]
> All examples in this guide use **synthetic** driver IDs (`D01`–`D18`), shift IDs (`S105`–`S106`), and dates from the repository test fixtures. Never paste real employee PII, emails, PINs, or database URLs into prompts or documentation.

---

## 1. Navigation & Shortcuts (`<= 2` Clicks)

All scorecard workflows live in **Manager Mode** under Tab 9: **`📈 Performance & Rankings`** (`src/ui/performance_tab.py`), which provides 5 sub-views:

1. **Hub Overview** — Fleet-wide period KPIs, daily trends, coverage status, and sortable driver table.
2. **Driver Scorecards** — Single-driver deep dive: attendance, raw/adjusted/credited productivity, pooled speeding, shift drill-down, coaching, frozen reviews, and Employee 1-on-1 Print/HTML export.
3. **Performance Exceptions** — Unified incident & exception eligibility ledger, 5 independent exclusion flags, single-source reclassification, and audit trail.
4. **Samsara Imports & History** — Copyable Samsara export prompt, 1..N CSV dropzone, identity resolution, 3-tier preview & reconciliation, guarded commit, and safe batch reversal (Undo).
5. **Performance & Ranking Config** — Ranking weights, shift clock cutoffs, shadow comparison (`Legacy` vs `Performance Scorecard`), reviewed mode switch, and immutable ranking snapshot history.

### Direct Scorecard Shortcuts & Return Cues
You can jump into a driver's scorecard (or exceptions) in **1–2 clicks** from operational tabs:
- **Hub Overview** → Select any driver row to jump directly to **Driver Scorecards** for that driver and active date window.
- **Individual Driver Schedules** (`👤 Individual Driver Schedules`) → Click the Manager scorecard shortcut button to queue **Driver Scorecards** for the selected driver.
- **7-Vehicle Master Schedule** (`📅 7-Vehicle Master Schedule`) → Click the scorecard shortcut button to queue **Driver Scorecards** for the selected driver.
- **Driver Availability & Custom Rules** (`📋 Driver Availability & Custom Rules`) → Click the scorecard shortcut button for any driver profile.
- **Call-Out & Reliability Stats** (`📊 Call-Out & Reliability Stats`) → Click the scorecard shortcut button for a driver, or **`🚨 Open Performance Exceptions`** to jump to **Performance Exceptions**.
- **Reciprocal Return Cue:** Both **Driver Scorecards** and **Performance Exceptions** display a return cue pointing back to **`📊 Call-Out & Reliability Stats`** (Tab 8) whenever you need to log, reclassify, or revert attendance incidents.

---

## 2. Repeat Weekly Samsara Update Workflow

### Step 1: Copy the Exact Samsara Export Prompt
Open **Samsara Imports & History** (or [SAMSARA_AI_EXPORT_PROMPT.md](SAMSARA_AI_EXPORT_PROMPT.md)) and copy the prompt block verbatim. Replace `[TAG]` and the inclusive Pacific (`America/Los_Angeles`) start dates `[YYYY-MM-DD]` through `[YYYY-MM-DD]`.

The prompt requests up to three UTF-8 CSVs:
- **CSV 1 — Driver Summary:** One row per tagged driver (including deactivated and zero-shift drivers).
- **CSV 2 — Shift Detail (Authoritative):** Individual shift records, including `Speed-tracked driving duration (HH:MM)` when available. **CSV 2 is required for every commit.**
- **CSV 3 — Hub Summary:** One row per hub metric with `Metric,Value,Basis / note`.

### Step 2: Drop 1..N CSVs in Any Order or Filename
Drag and drop 1 to N CSV files into the single upload dropzone. File routing inspects the **CSV headers** (not filenames), so files can be dropped in any order or with any filename.
- Raw uploaded CSV bytes are never persisted to the database; only parsed shift records, reconciliation summaries, and SHA-256 source digests are stored.

### Step 3: Resolve Driver Identities
Every unrecognized or ambiguous source driver name must be resolved before committing:
- **`Map to Active Driver`** — Links the Samsara name/ID to an existing active `DriverProfile` and saves the mapping for future imports.
- **`Archived`** — Records the driver under an archived performance identity (`archived:<id>`) for historical continuity without cluttering the active scheduling roster.
- **`Skip`** — Excludes the driver's rows from this batch (if skipped rows have shifts, CSV 1 reconciliation raises a `Yellow` notice showing the excluded shift/hour impact).

> [!IMPORTANT]
> Samsara imports **never** create new active roster profiles (`DriverProfile`). Active drivers are managed exclusively in `📋 Driver Availability & Custom Rules`.

---

## 3. Three Preview Alert Tiers & Reconciliation Rules

Every upload generates a read-only, deterministic **Import Preview** bound to a SHA-256 `preview_fingerprint` before any database write occurs.

| Tier | Badge | Behavior | Typical Causes |
|---|---|---|---|
| **Green / Blue** | `🟢 Green / Blue · Handled Automatically` | Commit allowed without extra acknowledgement (zero-write no-op for exact committed duplicates) | Exact matches; minor display rounding drift within `±2 min` or `±0.02 pp`; zero-shift drivers; exact committed duplicate / unchanged overlap (`DUPLICATE_COMMITTED_BATCH_DIGEST` / `DUPLICATE_COMMITTED_FILE_DIGEST`) |
| **Yellow** | `🟡 Yellow · Review & Acknowledge` | Commit allowed **only** after checking the explicit acknowledgement box for the current preview | Material summary drift (`>= ±3 min` or `>= ±0.03 pp`); historical shift changes with Before → After diffs (`HISTORICAL_SHIFT_MODIFIED`); missing speed-tracked denominator (with or without CSV 1 bridge); skipped driver with shifts; missing explicit PT window on summary CSVs |
| **Red** | `🔴 Red · Fix Required` | **Hard block** — Commit button is disabled | Missing CSV 2 Shift Detail file; unresolved driver identity; unresolved ambiguous/anchor-changed shift match; malformed required fields |

### Worked Examples: Tolerances, Speeding Denominator & CSV 1 Bridge

1. **Duration Tolerance (`±2 min` inclusive):**
   - Authoritative CSV 2 total drive time = `631:10` (`2,272,200 s`); CSV 1 reports `631:12` (`+2 min` drift) or `631:09` (`-1 min` drift) → **`Green / Blue`** (automatic).
   - CSV 1 reports `631:13` (`+3 min` drift) → **`Yellow`** (material duration mismatch; CSV 2 shift records take precedence).

2. **Percentage Tolerance (`±0.02 pp` inclusive):**
   - Authoritative CSV 2 pooled speeding = `0.40%`; CSV 1 reports `0.41%` (`+0.01 pp`) or `0.38%` (`-0.02 pp`) → **`Green / Blue`** (automatic).
   - CSV 1 reports `0.43%` (`+0.03 pp`) → **`Yellow`** (material percentage mismatch).

3. **Speeding Denominator & CSV 1 Bridge Validation:**
   - Pooled speeding % is always `100 × total_speeding_seconds / total_speed_tracked_seconds`. Total driving duration is **never** substituted as the denominator.
   - If CSV 2 is missing `Speed-tracked driving duration (HH:MM)` (or sums to `0`) for a driver, the preview checks whether a matching **CSV 1** row is **`Matched` (`VALIDATED`)**:
     - Exact PT reporting window match
     - Resolved driver identity
     - Exact integer `total_shifts_worked` match
     - All checked durations within `±2 min` and percentages within `±0.02 pp`
   - **Valid Bridge (`MISSING_SPEED_TRACKED_DENOMINATOR_BRIDGED`):** If CSV 1 is `VALIDATED`, the driver receives `Validated Summary (CSV 1)` speeding provenance, still flagged **`Yellow`** for manager acknowledgement.
   - **Withheld Bridge (`MISSING_SPEED_TRACKED_DENOMINATOR_UNAVAILABLE`):** If CSV 1 is `MISMATCHED` (e.g., shift count off by 1, duration off by `>= ±3 min`, or % off by `>= ±0.03 pp`), `UNVALIDATED`, or the PT reporting window changes, **Yellow acknowledgement can NEVER validate a bad speeding denominator or mismatched CSV 1**. The bridge is withheld and speeding displays `Exact Pooled % Unavailable (speed-tracked denominator missing)`.
   - **Window-Change & Preview Invalidation:** Changing the PT reporting window, uploaded files, identity decisions, or shift match decisions computes a new `preview_fingerprint` and **automatically resets** any previously checked Yellow acknowledgement checkbox.

### Synthetic 104-Shift Acceptance Reconciliation Example
From the repository acceptance fixture ([tests/fixtures/scorecards/expected.json](../tests/fixtures/scorecards/expected.json)):
- **PT Window:** `2026-12-09` through `2026-12-22` (inclusive shift start in `America/Los_Angeles`).
- **Drivers:** `38` tagged (`14` deactivated, `18` with activity; `D01`–`D17` mapped, `D18` archived; zero-shift rows ignored for activity).
- **Shift Filtering:** `106` raw CSV 2 rows → `2` out-of-window rows excluded (`S105`, `S106`) → **`104` accepted shifts**.
- **Driving & Break:** Total drive `2,272,200 s` (`631:10`), mean drive **`06:04`** (`n = 104`), mean break **`01:04`** (`n = 104`).
- **Duty Completeness:** `5` shifts have incomplete duty logs (`duty_missing = 5`), so mean on-duty is **`07:09`** (`n = 99`). Those 5 shifts remain included in driving, break, threshold counts, and speeding.
- **Duration Thresholds:** `>= 6:00`: `80` | `>= 6:30` (390 min target): `51` | `>= 7:00`: `10` | `< 6:00`: `24` | `< 4:00`: `9`.
- **Pooled Speeding:** `8,880 s` speeding / `2,205,660 s` speed-tracked = **`0.40%`** (displayed rounded half-up to `0.01 pp`; unrounded values used for scoring).

---

## 4. Reading Hub Overview, Driver Scorecard, Exceptions & 1-on-1 Handouts

### Raw vs. Adjusted vs. Credited Metrics & Ranking Eligibility
- **Raw Metrics:** Direct integer-second totals and means from authoritative CSV 2 shifts in the selected window.
- **Adjusted Metrics:** Excludes shifts linked to active `PerformanceException` records with the corresponding exclusion flag set.
- **Credited Metrics:** Caps each adjusted eligible shift's driving time at the daily target (`min(driving_seconds, target_seconds)`, default `6:30` / `390 min`) before averaging (`credited_avg_driving_seconds` and `credited_drive_score_pct = 100 × sum(min(drive_s, target_s)) / (eligible_n × target_s)`), so over-driving on long days cannot mask short shifts.
- **Ranking Eligibility & Defaults (`Performance & Ranking Config`):** `use_scorecard_ranking_inputs` defaults to `False` (Legacy mode). In Scorecard mode, `min_performance_shifts` (`min_n`) defaults to `5`, with default weights `50` Credited Drive / `30` On-Time / `20` Pooled Speeding (optional Target Attainment and Short / Incomplete Shift Rate weights default to `0`). When a metric is unavailable or has `< min_n` eligible shifts, its weight is renormalized across the remaining available metrics for that driver; if no scorecard metric qualifies, the driver receives a neutral **`50.0`** fallback score.
- **Departure Delay (`First drive segment`):** Informational productivity indicator only (`[-90, +180]` min guard bounds). It is non-ranking and is **never** used as attendance or late-arrival proof; `On-Time %` comes strictly from the verified attendance ledger.

### Performance Exceptions & 5 Independent Exclusion Flags
In **Performance Exceptions**, each exception carries **5 independent boolean flags** (`ExceptionExclusionFlags`):
1. `exclude_from_attendance`
2. `exclude_from_punctuality`
3. `exclude_from_drive_time`
4. `exclude_from_target_rate`
5. `exclude_from_incomplete_rate`

> [!NOTE]
> Exclusion flags **never** infer speeding forgiveness. Speeding metrics remain governed strictly by speed-tracked shift records (or a validated CSV 1 bridge).

### Quick-Log Optional Timing Fields & Single-Source Reclassification
- **Blank vs. Zero (`blank = None` vs `0 = 0`):** In Live Board Quick-Log, Daily Quick-Log, and the ad-hoc call-out log, leaving `Call-Out Notice (min)` (`Notice Given (minutes)` in ad-hoc log) or `Minutes Late` blank records `None` (unknown timing). Entering `0` records `0` minutes explicitly.
- **Single-Source Reclassification:** Reclassifying a Call-Out or Tardiness incident in **Performance Exceptions** updates the underlying attendance ledger row in place—preserving a single source of truth without creating duplicate incidents.

### Private Coaching, Frozen Reviews & Employee 1-on-1 Handout
- **Coaching Records:** Private `manager_notes` and `agreed_objectives` are scoped strictly to the selected driver (switching drivers resets transient form state so notes never leak across drivers).
- **Frozen Performance Reviews:** Saving a review snapshot persists an immutable `kpi_payload` (`PerformanceReviewSnapshotDTO`) so historical reviews always render their exact point-in-time numbers regardless of later imports or policy edits.
- **Employee 1-on-1 Print Preview & HTML Download:** Generates a self-contained HTML handout from a strict allowlist (`EmployeePrintScorecardDTO`). Confidential `manager_notes`, internal ranks/tiers/floors, raw exception `custom_reason` text, other employees' names, and secrets/URLs are excluded or redacted. Open the downloaded `.html` file in a browser and use **Print → Save as PDF** to share with the driver.

---

## 5. Distinguishing Recovery & Control Actions

Do not confuse **Ranking Mode Switch**, **Batch Reversal / Undo**, and **Database Migration Downgrade**. They operate at completely different layers:

| Action | Where It Runs | What It Changes | What It Preserves | Audit / Snapshot Effect |
|---|---|---|---|---|
| **1. Ranking Mode Switch** (`False ↔ True`) | UI: **Performance & Ranking Config** (`use_scorecard_ranking_inputs`) | Switches active within-tier ranking inputs between Legacy metrics and Scorecard inputs (default stays `False` until reviewed activation) | All Samsara shifts, batches, exceptions, coaching, frozen reviews, and legacy metrics | Appends an immutable `ranking_snapshots` row (`CAUSE_MODE_ACTIVATION` / `CAUSE_MODE_DEACTIVATION`) |
| **2. Batch Reversal / Undo** | UI: **Samsara Imports & History** | Reverses **only** the target batch's owned shift inserts and updates in safe topological order (`Undo Batch #B before Batch #A`), marking the batch `rolled_back` | Manual exceptions, coaching records, frozen reviews, saved identity mappings, and prior ranking snapshots | Appends one `CAUSE_SAMSARA_REVERSAL` ranking snapshot in the same transaction |
| **3. DB Migration Downgrade** (`0005 → 0004`) | CLI (DBA/Operator only): `alembic downgrade 0004_driver_rankings_and_excused` | **Schema rollback** — drops all 12 `0005` scorecard tables and `0005` additive columns | All `0004` tables, rows, checks, and indexes | Discards all `0005` scorecard data (always take a verified DB backup first) |

---

## 6. Degraded Database & Stale Conflict Recovery

- **Degraded Database (`db_read_error`):** All mutations—Samsara commits, batch reversals, exception edits, coaching saves, Employee 1-on-1 print generation, and ranking mode switches—are disabled fail-closed until database connectivity is restored.
- **Two-Manager / Stale Conflicts:**
  - **Import Preview:** If another manager commits a batch or edits data while your preview is open, the commit is rejected as stale. Re-run preview, review any updated diffs or Yellow alerts, and re-confirm acknowledgement before committing.
  - **Batch Reversal:** If a newer committed batch modified shifts touched by an older batch, reversal is blocked with `recommended_safe_order` (e.g., `Undo Batch #2 before Batch #1`). Reverse dependent batches in the listed order.
  - **Ranking Mode Activation:** If underlying data, policy, or the reviewing manager changes between loading the shadow comparison and clicking **Activate Scorecard Ranking Mode**, activation is rejected (`StaleActivationComparisonError`), consent is reset, and the refreshed comparison is shown for re-review.
