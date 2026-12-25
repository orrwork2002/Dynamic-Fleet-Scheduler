# Driver performance scorecards · Execution roadmap

**Branch** `feat/driver-performance-scorecards` from `62eecbbdfd94b42c8f013a79476d1bfe5081b996`. **Checkpoint** Tasks 1–15 accepted. Preserve the commits for 16–18 and hold their acceptance at `b4c996a`. Start at R01 only on explicit resume. No release approval. [Confirmed design](PERFORMANCE_SCORECARDS_HANDOFF.md) · [Prior roadmap](archive/ROADMAP-driver-rankings-9f24a9c.md) · [Prior handoff](archive/HANDOFF-driver-rankings-9f24a9c.md).

## Acceptance Checks

- **A1:** The old and new schema both have a tested recovery path (D-005, D-014c/g/h/i). - *Try:* Upgrade a populated 0004, reload the roster, downgrade and upgrade in isolation. Verify old rows, new defaults, constraints, incompatible precreation rejection and an actual restore.
- **A2:** A manager can reconcile the three exports and see exactly what will change (D-014d/h). - *Try:* Drop renamed CSVs in any order, map one archived driver, reconcile the fixture below and compare against CSV 2 alone. Verify red blocks, yellow requires current acknowledgement and green/blue adds no steps.
- **A3:** A batch succeeds once or changes nothing (D-008, D-014h/i). - *Try:* Repeat it, overlap it, correct a row, fail the final write and roll back a correction. Inspect durable data from a different connection, including protected manual edits.
- **A4:** Each raw and adjusted number explains its observations and exclusions (D-014c–g). - *Try:* Select the fixture, change the range, excuse a short shift, compare periods and trace drive, duty, punctuality and pooled speed to individual inputs.
- **A5:** Attendance, exceptions and coaching preserve the manager’s intent (D-003, D-010, D-014e/g/i). - *Try:* Use Quick-Log in two sessions, reclassify deliberately, change one eligibility flag and reload a saved review after changing current data.
- **A6:** The legacy policy remains in force until a manager reviews and activates the current comparison (D-013a–d, D-014c/d/i). - *Try:* Compare, invalidate a preview, activate in an isolated test, reverse it and inspect immutable snapshots. Check the cap, missing metrics, tie order, hard floors and pins.
- **A7:** The same permitted ranking reaches preview and all six solve paths without changing existing assignments (D-008, D-013, D-014c). - *Try:* Run the same synthetic roster with flags off and on, then induce shortage, a grounding and a failed solve. Diff stored schedules and manual edits.
- **A8:** Every privileged surface denies unauthorized calls and print is safe to hand to one employee (D-001–003, D-014b/i). - *Try:* Run the matrix below, inspect manager-to-driver transitions and search the downloaded HTML, exports and payloads for seeded secrets and other employees.
- **A9:** Manager tasks are reachable and usable (D-014a/e–i). - *Try:* Reach the intended scorecard in at most two clicks from each shortcut, complete a repeat weekly update in under two minutes, save a review and print. Check desktop and a measured viewport below 640 CSS px.
- **A10:** Results can be independently reproduced on the same candidate (handoff §§5–6, D-011). - *Try:* Repeat both verification suites, app walkthrough, migration and blind review at the recorded revision. Inspect the manager guide, export instructions, formulas and unverified items before owner sign-off.

## Resuming Wave 4B

**Dispatch only one row from [SCORECARD_STEPS.md](SCORECARD_STEPS.md) at a time per eligible track.** Numbered tasks preserve the original acceptance and scenario mapping. They are not work orders. Each assignment has one independently testable concern. The table gives permitted paths and required proof. Keep its implementation, affected callers and tests together. Retain all requirements below, including the Wave 2 correction, privacy matrix, original independent tests, two-stack verification and final browser checks.

- The coordinator resumes the same Goal and native board with the existing branch. Never replay setup, reapply fixtures, rewrite history or treat the acceptance hold as a rollback. The approved base stays `62eecbbdfd94b42c8f013a79476d1bfe5081b996`.
- Read the two Devkit rules on reuse and silent failures. During 4B, run R01 through R15 in table order across Tasks 16–18. Keep the Task 18 tip as the repair base. Only the coordinator can lift the 4B hold after independent review, P2, evidence, scoped receipts and a separate handoff. Do not dispatch 19a while held.
- Keep the original coordinator and verifier responsibilities. Require a fresh worker at each existing boundary and after at most three related rows. Keep a single writer on shared files. Treat 50–300 lines as a soft planning guide only. Size alone never triggers a split, stop or exception approval. Require reuse of canonical helpers. Separate unrelated behavior even in a small diff. If a shared owner falls outside the permitted paths, resolve its scope before editing instead of duplicating logic.
- The full acceptance case and original task tests still apply. Task 43 freezes the builder candidate. Keep Task 44 and A10 open for a separate, owner-initiated blind review.

## Execution order

| Wave | Work and dependency | Why this boundary exists | Exit evidence |
|---|---|---|---|
| 1 | Characterize 9f24a9c, freeze examples, types and authorization | Tests designed after scoring can repeat its arithmetic mistakes | Baselines, independent expected values, explicit denial |
| 2 | One ORM owner, then one isolated 0005 migration | Both schema definitions must agree before writers exist | Schema comparison, positive and negative migrations |
| 3 | **/swarm** for CSV ingestion and metric computation | Both consume the same frozen value types. Neither calls the other | Two clean track diffs followed by Task 13 at the next entry |
| 4 | Attendance, manual records and manager read services | One incident must have one source and one effective classification | Reload, stale-write and historical-review tests |
| 5 | Ranking inputs, both consumers, reviewed activation and snapshots | Preview and solve can drift if updated independently | Legacy parity, same-input parity, atomic configuration |
| 6 | One writer for batch preview, commit and reversal | The transaction spans mappings, shifts, summaries, revisions and rankings | Failed-last-write, concurrent commit and rollback proofs |
| 7 | **/swarm** for self-contained manager views | Interfaces are stable after W6. Writers own distinct files and widget prefixes | Isolated view tests against real services, then joint import smoke |
| 8 | One integrator for routing, legacy tabs, shortcuts and session transitions | A selected driver in state alone does not prove visible navigation | Nine tabs, role transitions and complete manager journey |
| 9 | Operator docs, combined verification, then independent review | A merged application and earlier isolated checks can behave differently | Exact candidate evidence, advisory verdict, separate owner decision |

**Use this plan by pointer.** Find a chat in the execution map at the end, then use its fenced launcher. Each task lists the union of possible paths. Only the current row grants write access. Read the applicable decision, proof and guardrail sections on demand. Do not paste the entire roadmap into every worker. Treat the 18 boundaries as context and evidence checkpoints within the approved implementation run.

The next wave depends on the preceding integrated result. After the R01–R15 repair sequence, follow the numbered tasks and their rows in order per track. Parallel tracks start from one clean SHA and may read only already-landed shared code. A failed join holds dependent work. Do not publish or deploy an intermediate migration, half-written workflow or alternate scorecard configuration. Keep verified local work moving if an external gate alone is unavailable, record that gate as **unverified** and withhold final Ship. No production DB, employee records, outbound messages, deployment, main merge or default activation. No additional dependencies or external analytics.

## Audit Coverage

Planning inspection at `9f24a9c` covered the four supplied files, three layer guides, migration checklist, current roadmap and handoff, CI and selected implementation seams. The initial handoff was untracked. Planning preflight was refreshed at 62eecbb, which adds only that document including the owner’s three preview tiers. The application code is unchanged. Verify its presence in each worktree. The scheduler has no root `AGENTS.md` at this revision. The inspected planner and runners are in `$HOME/repos/agy-config/dev-kit` at local revision `5bd4121`. Recheck availability at launch.

| Search across app.py and 39 tracked Python files under src | Matching lines / files | Planning implication |
|---|---:|---|
| Snapshot type, policy construction and live/bundle evaluation | 60 / 10 | `ranking_store.py:1562,1651` has two loaders. `rankings_tab.py:222,248,808` reconstructs policy. Exercise save, acknowledgement and rerun with nondefaults. |
| Call-out response, both ledger ORMs and write entry points | 111 / 9 | Inspect both Quick-Logs, direct services and the swap portal. Preserve existing row identities and conflict checks. |
| Downloads, calendar, export, quick-log flags and session purge | 55 / 13 | Verify serialized content and secondary views including old and draft schedules, emails and workbooks. |
| Role, auth-context and passcode helpers | 113 / 24 | `auth.py:619` can derive implicit UI context. Follow `ranking_store.py:118` and reject missing context before calling `require_manager`. |

The counts measure search coverage only. No exhaustive frontend, solver, exporter or persistence audit was performed. Recheck all constructors, seed/read fallback, write callers, removals, background jobs and downstream representations when locking each task. Treat solver, mid-cycle allocation, role-masked exports, board bundle, Excel import and unrelated swap internals as regression targets unless a failing case proves an edit necessary. Only `src/ui/individual_schedule.py` failed a read-only format preflight across 31 existing Python files. Recheck actual targets and isolate any formatting debt, including this file, in a mechanical commit with AST parity and Python 3.11 syntax compatibility before behavior.

## Module contracts

| Owner | Owns and returns | Boundary |
|---|---|---|
| `src/performance_models.py` | Typed immutable shift, identity, batch, diff, window, policy input, incident, coaching, review, metric, driver/hub and print projections | Dates, integer seconds, optional fields, eligibility by metric, skipped reason, source batch, coverage and version. No ORM, UI or side effects. |
| `src/samsara_csv.py` | Header detection, parsing, normalized matching candidates and row differences | Receives reference data as values. Never guesses ambiguous identities. No DB. Service compares summaries with engine output. |
| `src/performance_engine.py` | One deterministic reduction over shifts, verified attendance, exceptions and policy | Raw, adjusted, credited values, counts, reasons, sources, coverage and comparisons for all consumers. Never imports parser or store. |
| `src/scorecard_export.py` | Pure escaped print renderer over a restricted employee projection | Guarded service builds allowlist server-side. No full record passed to template or browser. |
| `src/database.py` and `alembic/versions/0005_driver_performance_scorecards.py` | Matching ORM and DDL only | No ingestion or policy logic. Applied migrations remain unchanged. |
| `src/performance_store.py` | Async, explicit manager context, bounded reads and same-session writes for new tables | Accept an existing session, flush only. No caller-owned commit, UI state, ranking imports or nested event loop. |
| `src/performance_service.py` | Authenticated use cases, schedule and ledger joins, reconciliation, import transactions, reviews and redaction | Supplies one consistent data cut. Calls lower modules only. One outer transaction per action. See the refined ownership below. |
| `src/ranking_engine.py` and `src/ranking_store.py` | Pure per-driver scoring and existing bundle/live callers, config mutation and snapshot coordination | Both loaders use the same transaction-scoped input adapter over the lower store and engine. Keep `DriverRankingSnapshot` unchanged. No import back into performance service. |
| `src/attendance_service.py`, `src/swap_routes.py`, `src/board_actions.py` | Existing incident authorities, optional arrival and notice fields, reclassification and redacted responses | Reuse stored attribution, natural keys, category parity and stale-write checks. |
| `app.py`, `src/ui/performance_tab.py` and five views | Manager router, selected sub-view, one-shot navigation, namespaced widgets and degraded-state handling | Only UI invokes existing sync bridge. No SQL, sessions, solver policy or arithmetic in views. |

**Call direction.** UI → guarded performance service → ranking store or performance store → database. Ranking store may read typed inputs from performance store and invoke pure engines. No reverse import. Share a single lower-level input assembler for preview, batch overlay and live DB reads. Keep I/O outside the engines. A preview uses read-only loaders with `seed_defaults=False`. A committed snapshot uses a flushed transaction, including its pending changes. Never let an admin tab’s fallback defaults become the live solver’s inputs.

### Ownership after the acceptance hold

| Owner | Contract |
|---|---|
| `src/schedule_ledger_store.py` | One authenticated, session-bound source of schedule slots and verified attendance facts. Both stores consume it. No imports from ranking, scorecards, UI or the service layer. Preserve consumer-specific details. |
| `src/auth.py` and `src/attendance_time.py` | One actor formatter in the existing auth layer. One UTC normalization boundary for attendance data. Reuse existing helpers where semantically identical. |
| `src/scorecard_comparison.py` and `src/ranking_history_store.py` | Comparison is read-only. Config and import transactions use the same history writer in their existing session. No independent commit. |
| `src/samsara_preview.py` and `src/samsara_import_store.py` | Resolve and reconcile proposals using existing parser and engine APIs. Isolate persistence of import rows, mappings and revisions in the lower store. |
| `src/samsara_import_service.py` and `src/samsara_reversal.py` | Orchestrate one protected commit or reversal through the shared lower store. Keep import transaction code out of the existing performance service. |
| `src/ui/scorecard_coaching.py` and `src/ui/samsara_import_history.py` | Optional focused renderers owned by their respective Wave 7 tracks. Use the track’s state prefix and authorized public APIs. |

These refinements supersede broader assignments above. Future paths are allowances, not an obligation to add a module. Reuse canonical behavior. Before edits verify actual callers, test coverage and dependency direction. A new owner outside the table requires a reviewed scope amendment.

## Alembic 0005 design

**Revision** `0005_driver_performance_scorecards` is the requested 34-character filename stem. Use **`0005_driver_scorecards` as the revision ID** so it fits the 32-character version column verified in the installed `alembic/ddl/impl.py:169`. `down_revision = "0004_driver_rankings_and_excused"`. Verify the actual graph and one head before writing operator commands. All details beyond the handoff are proposed implementation choices, subject to equivalent tested refinements.

| Existing table | Additive columns and checks | Why |
|---|---|---|
| `ranking_policy_configs` | Non-null `use_scorecard_ranking_inputs BOOLEAN DEFAULT false`, `driving_target_minutes INT DEFAULT 390`, `min_performance_shifts INT DEFAULT 5`, `morning_shift_start_time TIME DEFAULT '06:00'`, `afternoon_shift_start_time TIME DEFAULT '14:30'`, `shift_midpoint_cutoff_time TIME DEFAULT '12:00'`, `short_shift_display_minutes INT DEFAULT 360`. Positive target, minimum and threshold. Validate ordered clock settings. Keep `lookback_days` and tier controls. | One persisted policy, independent source switch. Validate in ORM, service and DDL. |
| Same singleton | Proposed five nonnegative finite fixed-point weights `scorecard_drive_weight`, `scorecard_on_time_weight`, `scorecard_speed_weight`, `scorecard_target_weight`, `scorecard_incomplete_weight` default 50/30/20/0/0. | Isolate from legacy custom metric keys and fallback seeding. Never rewrite the old definitions. Use the editable short threshold for the optional rate. Always show fixed 6h/4h counts. |
| `call_out_records` | Nullable `scheduled_start_time`, `cancelled_at` as timezone-aware instants, `notice_minutes INT CHECK >= 0` when present. | Preserve old quick entries and unknown notice. A missing value is distinct from zero. |
| `tardiness_records` | Nullable `scheduled_start_time`, `actual_arrival_time` as timezone-aware instants, `minutes_late INT CHECK >= 0` when present. | Show exact events and total/average minutes over known values only. Keep both old excusal/category checks. |

**New tables.** Use named `pk_`, `fk_`, `uq_`, `ck_` and `ix_` objects, integer surrogate IDs, timezone-aware actor timestamps, SQLAlchemy types with SQLite parity and PostgreSQL JSONB for sanitized structured payloads. Use native scalar columns for joins, counters, constraints and indexes. Canonical identity below means a namespaced normalized scheduler name or an immutable archive key. Never reference the replaceable `driver_profiles.name` row by FK. Historical rows retain their identity even if a mapping changes. No cascading deletes into human or audit data.

| Table | Data, constraints and access path |
|---|---|
| `samsara_import_batches` | Status preview/committed/rolled_back, inclusive PT dates with start ≤ end, sanitized basenames, per-file SHA-256 hashes, canonical ordered-set digest, reconciliation, counts, preview digest, yellow issue acknowledgements, actor and commit/rollback times. Index window and status. Unique committed digest + window for active batches, recheck under lock. No raw blobs. |
| `performance_archived_drivers` | Stable ID, display label, optional external ID unique where present, creator and timestamps. Index normalized label without demanding unique names. No roster side effect. |
| `samsara_driver_mappings` | Unique namespaced source key (stable ID first, otherwise normalized name only if unambiguous), source label, exactly one scheduler name or archived ID, actor, timestamps and version. Preserve mapping decisions through batch rollback. |
| `samsara_shift_records` | Stable ID, identity, PT start date, start/first-drive/last-drive/off instants, drive/break/speed seconds, nullable duty/tracked seconds, incomplete flag, allowed quality codes, external shift ID, natural key, source and last-update batch FKs, version. Unique source shift ID where present and collision-checked fallback key. Index identity/date and date. Check nonnegative durations and valid denominators. |
| `samsara_shift_revisions` | Batch FK, stable logical shift key, sequence, operation insert/update, immutable sanitized before/after including prior batch/version, resulting version. Unique batch/key/sequence. No required FK to a row a rollback must remove. |
| `samsara_driver_summaries` | Batch FK, source identity key, resolved identity if any, status, reporting dates, normalized counts/durations, decimal pooled percentage and precision, validation result and covered-row fingerprint. Unique batch/source key. Index identity/window. |
| `samsara_hub_summaries` | Batch FK, metric, typed value/unit, safe basis, validation delta. Unique batch/metric. Keep original report totals distinct from accepted activity. |
| `performance_exceptions` | Identity, shift date, optional schedule tuple (date, vehicle, shift key), nullable shift FK with SET NULL plus durable logical key, occurred_at, duration_minutes ≥ 0, category, custom reason, notes, excusal, five exclusion booleans, active flag, version, creator/updater and times. Index identity/date and linked shift. Preserve links on reversal. |
| `performance_exception_audit_logs` | Exception FK restricted, actor, action, before_json, after_json, created_at. Index exception/time/id. Append-only. Validate event transition and append in the same transaction. |
| `driver_coaching_records` | Identity, coaching date, agreed objectives, confidential manager notes, follow-up date, status Open/In Progress/Completed, actor/time pairs, version. Index identity/date. |
| `performance_review_snapshots` | Identity, as-of, window, actor, immutable KPI/eligibility/source snapshot and optional coaching FK. Index identity/as-of. Historical render never re-evaluates a changed policy. |
| `ranking_snapshots` | Immutable event ID, cause, optional batch FK, actor/time, window, mode, policy, weights, input summary, per-driver computed/final ranks, tiers, contributions, skipped reasons, bounds and scores. Unique event and index time. Never embed notes or addresses. |

**Migration proof.** Compare a populated 0004 database, a clean install, a matching `create_all` precreation and an incompatible lookalike. Inspect shape, defaults, indexes and constraints before skipping any existing object. Fail safely on incompatible shape. Keep offline SQL deterministic. For populated PG tables use `SET lock_timeout = '5s'`, `SET statement_timeout = '30s'` and phased `NOT VALID` → `VALIDATE CONSTRAINT` for eligible checks/FKs. Use concurrent index creation outside the transaction for new indexes on populated tables. No volatile full rewrite or historical revision edits. Verify SQLite batch-alter parity and offline PG SQL, then round-trip 0004 → 0005 → 0004 → 0005 on a verified direct disposable PG endpoint in an isolated schema. Assert `current_schema()` before operations, never target public or log credentials. Verify constraints, JSON, locks, persistence, swap tests and startup there.

**Recovery.** A manager can disable the input source without deleting history. A batch reversal restores affected values only. A schema downgrade drops feature data. Before any future shared migration require a restorable backup and tested restore. Stop dependent writers, export feature data, use the previous compatible app, remove dependent children and indexes before parent objects and drop only 0005 additions. Compare legacy row counts, checks and values. Never claim downgrade can reconstruct discarded records.

## Calculation and transaction rules

**Calendar and population (D-014d–f).** Use `America/Los_Angeles` and the local date the shift began, inclusive. Store timestamps as instants, preserve local dates and offsets. Resolve overnight times by event order, check elapsed time in UTC and flag ambiguous/nonexistent wall times for resolution. Do not infer missing events from zero. Display departure and return as first and last drive segments. Filter roster by `DriverProfile.shift_type` and archived activity by the configured noon split. Compute delay from the individual shift’s actual PT start class, even on a cross-shift pickup. Within each driver/date/class use only the first qualifying departure in [−90,+180] minutes relative to 06:00/14:30. Show secondary, missing or outlier segments as N/A. No schedule matching for this indicator, attendance inference or ranking effect.

**Raw and adjusted (D-014e/g).** Use total seconds and eligible counts, including the applicable n alongside each mean. Never average driver averages. Missing duty start, finish, duration or a recognized incomplete note removes only the duty observation. Preserve unadjusted drive, eligibility on other metrics and counts ≥360, ≥configured target, ≥420, <360 and <240 minutes. Also keep the fixed 390-minute comparator for export validation if the target changes. Report short shifts with reasons and unresolved short shifts with one action. No forced classification. Combine call-outs, time_off/giveaway requests with status and late-cancellation exceptions as a chronological history. Do not count requests as proven absences. Link one incident once, use explicit scheduled keys for attendance effects and the latest valid classification. Preserve all explanations even when several exclusions affect one observation.

Exceptions support `tardiness`, `absence`, `late_cancellation`, `early_departure`, `incomplete_shift`, `vehicle_failure`, `weather_interruption`, `mandatory_meeting`, `training`, `management_directed`, `safety_fatigue_return` and `other` with custom label. Default the six operational causes from vehicle failure through safety return to excused, excluding attendance, drive, target and incomplete penalties. Persist independent `exclude_from_attendance`, `exclude_from_punctuality`, `exclude_from_drive_time`, `exclude_from_target_rate` and `exclude_from_incomplete_rate`. Never infer speeding forgiveness. A verified excused absence/tardy follows its ledger. Operational exclusions apply once to linked observations, never synthesize a violation. Legacy ranking inputs remain unchanged while off. Reclassify existing attendance through its owning service to avoid creating a second event.

**Tier and order (D-013a–d).** Use current/elapsed PT shifts through `get_hub_today()`, default 60 days, presets 14/30/60/90 and custom. End dates of arbitrary dashboards do not rewrite the ranking period. N = max(0, scheduled − excused absences). Reliability = clamp(100 × [1 − (unexcused absences + 0.5 × unexcused tardies)/N], 0, 100), using policy tardy weight and the existing N=0 fallback 100. Keep current rounding. Fewer than five effective shifts grants grace by default. Tier 1 at ≥95% or in grace retains bounds. Otherwise scale each weekly bound to `round(hard_min + α × (base − hard_min))` using α = clamp((reliability − 70)/(95 − 70), 0, 1) with configured thresholds and existing clamps. Active drivers only, separate AM/PM ordering by tier ascending, score descending, reliability descending, then case-insensitive name. Apply existing pin collision rules to final rank only. Test computed order separately from overrides.

**Within-tier inputs (D-014c/d).** Off keeps `shifts_finished_early` / on-time / `speed_percentage` at the existing 50/30/20 defaults, customizations, median rules, seeding and read-only fallback. On uses the following independently configurable weights. No reliability or availability contribution to scorecard scoring. Preserve the legacy availability default at zero and never enable it through scorecard configuration.

| Metric | Weight | Denominator and worked check |
|---|---:|---|
| Credited drive | 50 | 100 × sum(min(drive_s, target_s)) / (eligible n × target_s). For 435 and 315 minutes, raw 375, credited 352.5, score 90.3846. Test the reducer before sample gating or supply enough repetitions. Excuse just the second shift and check adjusted mean 435 and credited 390. |
| On time | 30 | 100 × (1 − unexcused late / verified eligible worked opportunities). Exclude excused absences and tardies and specific punctuality exclusions. Use the established verified attendance ledger, including Quick-Log without optional minute fields. Never infer arrival from telemetry. No eligible opportunities means unavailable. Keep legacy calculation and tier separate. |
| Verified pooled speeding | 20 | 100 × Σ speeding_s / Σ tracked_s. All eligible records need valid tracked values and a positive total. A verified zero numerator is valid. Invert fleet min–max across eligible active drivers, before shift sorting. Fewer than two observations skips comparison, tied spread is neutral 50 per existing convention. |
| Target attainment | 0 | 100 × eligible shifts meeting the target / eligible shifts. Recompute for current target. |
| Short/incomplete rate | 0 | Lower is better. Use 100 minus the eligible percentage below the operational threshold. A missing duty record is never a short shift on its own. |

Use full precision until display or existing final rounding. A validated CSV 1 driver percentage can bridge missing tracked duration only on an exact reconciled reporting window with matching identity, shift membership, totals and unchanged provenance. Badge **Validated Summary (CSV 1)** with batch ID. Respect declared rounding precision. When a denominator is missing, require yellow acknowledgement even if this bridge works. No summary averaging to produce a hub value. When eligible coverage changes, invalidate the bridge. Keep exact speeding duration visible with **Exact Pooled % Unavailable (speed-tracked denominator missing)**. CSV 3 and total drive time cannot provide a missing ranking denominator. Invalid contradictory data cannot be repaired with a convenient summary.

Apply minimum n per driver per metric, default five, then normalize surviving positive weights per driver. Scores 90 and 80 with speed unavailable give (50 × 90 + 30 × 80)/80 = **86.25**. Display normalized shares, contributions, n, provenance and skipped reasons. No eligible weights gives **50.0 · Insufficient Performance Data**. Never impute in the scorecard path. Keep the public snapshot and contribution shape compatible with every existing consumer. Test n=4/5, zero weights, one comparative driver, equal spread, both extremes and an inactive outlier. The source switch is independent of `config.use_rank_priority_mode AND policy.enabled AND bool(snapshots)`.

**Ingestion and conflicts (D-014h/i).**

1. Enforce bounded files, bytes, rows and field sizes before expensive processing. Select explicit limits using observed weekly file sizes and a bounded safety margin. Test each at and just above its limit. Parse strict UTF-8/BOM CSV with exact Section 4.1 header sets, aliases, arbitrary order, correctly quoted commas and optional additions. Reject conflicting normalized headers, malformed rows, invalid units, nonfinite percentages and invalid times. No filename routing, raw files, street-address fields, unrestricted source notes or raw error rows in storage, logs, HTML or exports. Reuse `sanitize_csv_text_cell` at export and escape HTML. Preview-only diagnostics may identify row/field and safe reason.
2. Require CSV 2 for activity writes. Treat CSV 1 and 3 as optional checks. Bind each summary to an explicit PT report window from trusted report metadata or the manager’s selected export period. Never infer full coverage from the first and last active rows. If the period cannot be established, withhold the bridge. Resolve stable IDs, saved mappings, exact names and canonical aliases. Conflicts or normalized collisions require manager resolution. Offer map, archive or skip. Default zero-shift deactivated rows to skip. Report skipped impact explicitly. A skipped shift stays out of accepted totals. Preserve original source counts. Never promote a driver into the roster.
3. Use source shift ID when available. Otherwise compare resolved identity, local date, trustworthy start instant and a stable distinguishing event. A date alone collapses segments. Duration and row position cannot identify a correction. Route changed anchors, newly supplied IDs or collisions to an explicit match/new decision. Exact repeats are no-ops. Compare both per-file hashes and normalized row identity across overlapping windows. Never delete a row merely absent from a partial file.
4. Show differences, warnings, covered dates, reconciliation and potential rank movement before commit. A discrepancy disables the affected validation claim. Apply the three-tier preview contract below at preview and commit. Compute a server-side preview identity over actor, source, mapped rows, current row versions, policy, effective attendance, roster, exceptions, window, preview issue IDs and rule version. Recheck it under the same transaction/locks before commit or activation. Reject stale previews with a fresh diff. Do not accept a client-provided acknowledgement boolean alone. Compare the submitted reviewed fingerprint to the server-recomputed value and the prior preview bound to the current manager. A generic policy setter cannot turn the switch on.
5. Serialize initially through the existing system lock, then metadata IDs 1→5 as needed, then feature rows by stable key. Respect D-008 in every path, including concurrent configuration and undo. Re-read after locking. One transaction owns batch status, mappings, rows, revisions, summaries and a ranking snapshot. One config transaction owns change plus snapshot. A writer must either share the relevant locks or use a verified version check so a concurrent mutation cannot invalidate an already checked preview. Every committed import and effective ranking config change/activation produces one immutable snapshot. No preview, duplicate, rejected or failed action creates one. Invalidate cached views only after commit.
6. Reverse only the batch’s changed set. Verify current versions still match its after-images. On later dependent edits, refuse the whole conflicting reversal with affected keys and a safe order. Restore prior source and update references, remove newly inserted rows from active storage, keep audit/review history, mappings, notes, exceptions and manual classifications including links via the logical key. Mark the batch rolled back, exclude its summaries, recompute current views and retain evidence of the reversal. An empty repeated undo has no effect. Do not touch a published schedule.

## Independent 104-shift fixture

Task 2 already installed the unchanged fixture. Do not reinstall it. Task 28 later installs its export prompt. The supplied synthetic files under `tests/fixtures/scorecards/` are test inputs, never live data. They pin an independently computed result before production code exists. Header strings come from handoff §4.1. Use `drivers.csv`, `shifts.csv`, `hub.csv` and `expected.json`. Test the exported bytes through the actual importer, persistence, reload, dashboard and driver drill-downs. Do not compute expected values using application functions.

| Check | Expected | How to falsify a faulty implementation |
|---|---|---|
| Population | 38 tagged, 14 deactivated, 18 with activity | D01–17 mapped, D18 archived with activity, 20 zero-shift drivers. D18 belongs in source totals and stays out of both active rankings. |
| Window | 106 shift rows → 104 starts Dec 9–22, 2026 PT | Exclude S105 on Dec 8 and S106 on Dec 23. Shift the window by one day independently. |
| Driving | 37,870 min = 2,272,200 s = 631:10. Mean 06:04, n=104 | Minutes are 9×210 + 15×314 + 370 + 27×375 + 380 + 41×395 + 10×420. Threshold boundaries are tested separately at ±1 second. |
| Duty and break | Duty 2,548,260 s / 99 = 07:09. Break 399,360 s / 104 = 01:04 | Five missing duty rows have drive minutes 210, 375, 375, 380, 395. Each complete duty duration is drive + 64 minutes. Removing their drive data fails the test. |
| Fixed thresholds | ≥6h 80 (76.92%), ≥6h30 51 (49.04%), ≥7h 10 (9.62%), <6h 24 (23.08%), <4h 9 (8.65%) | Assert exact counts and denominator before display rounding. Test a changed target without rewriting historical fields. |
| Speed | 02:28 / 612:41 = 8,880 / 2,205,660 = 0.40260058…% → 0.40% | Mean of the displayed shift percentages is 0.41%. Dividing by all drive time gives 0.39%. Both must fail. |
| Source checks | CSV 2 alone still produces exact totals with denominators | Remove tracked column, use reconciled CSV 1 for the exact driver period, then change dates, remove one row, alter a total or roll back. Each invalid bridge must disappear. |

Seed `DROP_ORIGIN_CANARY` and `DROP_DESTINATION_CANARY` in the two discarded fields. Scan all persistent objects including audit/revisions, snapshots, exceptions, logs, preview and downloads. Add a separate tiny adversarial case for exact thresholds, DST, invalid/missing values, second segments, ID collisions, correlations with manual records and stale summaries. Do not deform the fixed 104-shift case to make those tests fit.

## RBAC matrix

Parameterize each public service, store read/write, export, cached result and background entry independently. **Deny** means `AuthorizationError` before privileged reads or writes, no protected payload or changed data. UI must also hide unavailable controls. Test omitted and explicit None even with a manager ambient session. A driver PIN never unlocks performance. Use separate sessions and direct calls.

| Surface or action | None / public | Driver without PIN | Driver with own PIN | Valid manager | Failure control |
|---|---|---|---|---|---|
| Entry and normal published views | Passcode prompt only | Published masked | Published masked + authorized self | Manager views | Rotated passcode or reset PIN revokes stale access next interaction |
| Own call-outs and ordinary requests | Deny | No private record or submission | Own only, existing request scope | Full ledger | Other identity denied. For non-managers null excusal, category, notice, cancellation, schedule and internal metadata. |
| Overview, detail, history, trends, archived data, deep links | Deny | Deny | Deny | Allow | Tampered target and stale navigation fail closed |
| Import, mapping, preview, commit, batch list and rollback | Deny | Deny | Deny | Allow valid state | Stale preview, ambiguous key, unauthorized replay or degraded DB denies mutation |
| Incidents, reclassification, exceptions and audits | Deny | Deny | Deny | Allow valid action | Stale version, soft-deleted parent or duplicate action denied |
| Coaching, review or ranking snapshots, internal notes | Deny | Deny | Deny | Allow scoped read/create/edit as applicable | Immutable history cannot be edited even by manager |
| Policy, manual values, overrides, comparison, activation, solve inputs | Deny | Deny | Deny | Allow explicit action | Unreviewed activation and disabled solve denied |
| Employee print preview, HTML and download | Deny | Deny | Deny | Redacted allowlist only | Inspect markup, attributes, hidden content and rendered text |
| Live attendance Quick-Log | Deny | Deny | Deny | Healthy Live with no staged drag edits | Draft, Past, DB failure, staged edit or crafted invalid event rejected |
| Schedule, board JSON, ICS, calendar, swap/PTO, broadcasts | No operational content | Existing masked scope | PIN-gated self where allowed | Existing authorized scope | No performance, reasons, notes or tiers in driver/broadcast payloads. Full XLSX remains manager-only. |

Guard protected loads before render and revalidate existing passcode/PIN versions at entry. Exercise logout, lock, demotion, revoked sessions and a healthy rerun after failure. Scrub uploader contents, cached bytes, previews, IDs, selections, form values and all `perf_`, `_perf_`, `samsara_`, `scorecard_`, `coaching_`, `perf_exc_` and legacy keys through both purge paths. No plaintext secrets. A transient `db_read_error` disables writes and solves with a sanitized banner until recovery.

Printable content is limited to the selected employee, dates, attendance/punctuality, raw and adjusted productivity, safety with provenance, chronological shift facts, agreed objectives, follow-up, anonymized hub averages and sign-off. Never pass manager notes, raw reasons, identifiers for other people, rank, tiers, bounds, floors or internal metadata. Escape all text, including objectives. Test injected markup and other employee references in free text. Withhold unsafe content rather than leaking a name. Inline light CSS with `@media print`, one-click HTML download and browser print-to-PDF. No remote assets or scripts.

## Three-tier preview contract · D-014h owner addendum

**A preview can contain all three classes. Highest severity controls the action.** Show file, physical CSV row or record start (header = 1), field, driver or shift alias, reason and remedy where available. Use text and an icon as well as color. Never echo an address or unsafe raw input. Preview remains read-only for business data. Return a typed list of issues, counts by class, before/after rows, ranking impact, validation status by driver and a server-computed fingerprint. Include the source digest and acceptance status of each summary row. Identical decisions must hold in the service and UI.

| Tier | Classify and display | Server behavior and exit test |
|---|---|---|
| **Red · Fix Required** | Unrecognized file signature, missing required header, corrupt or unparseable record with exact row and field, unresolved ambiguous match, or a shift-bearing driver without a selected Map / Archived / Skip action. Show what to fix and retain unaffected choices. | No commit, even with a forged acknowledgement. For file-level header errors report line 1 and the missing or conflicting column. No partial file success. Supply valid input or resolve identity, regenerate and reclassify. Red plus yellow stays blocked. |
| **Yellow · Review & Acknowledge** | A real historical modification shows **Before → After**. A material CSV 1 or CSV 3 mismatch shows **Expected / Computed / Delta**, unit and source. Missing speed-tracked denominators show affected drivers and coverage, with any usable bridge distinguished. | Require an initially unchecked, explicit acknowledgement of the current yellow set. Reject direct calls, stale or replayed confirmation. Record actor, time, reviewed digest and acknowledged issue IDs in the committed batch. CSV 2 wins. Acknowledgement never validates a mismatched CSV 1 row, grants a denominator or supplies a score. |
| **Green / Blue · Handled Automatically** | Reordered columns, extra optional columns, exact duplicates and unchanged overlaps skipped, minor display rounding, blank duty timestamps and zero-shift deactivated summary rows defaulted to Skip. Show counts and **Duty log incomplete**. | No extra confirmation, reason or mapping requirement. A normal Commit is sufficient for new work. All-unchanged is a no-op without a new snapshot. Duty gaps remove only duty averages. Missing tracked speed on the same shift still raises yellow. |

**Tolerance interpretation for implementation.** Use an inclusive maximum absolute difference of 2 minutes for display-rounded HH:MM summary durations and 0.02 **percentage points** for displayed summary percentages, symmetrically. Use integer seconds and decimal comparisons against equivalently rounded display values. Keep ±1 and ±2 minutes and ±0.02 points automatic. Test ±3 minutes and ±0.03 points as yellow. Integer counts, identity and window membership must match exactly to validate. No tolerance for a modified historical CSV 2 row, even a one-minute correction. Extra precision must never excuse changed authoritative rows. Treat the limits as presentation tolerances, never adjust stored seconds or the fixture oracle to fit a summary.

**Required transition tests.** Mixed upload starts red → choose Archived → remaining yellow stays blocked → acknowledge → change a mapping or have another manager edit a row → old confirmation fails → re-preview and confirm → commit once. Check both the button and a direct server call. A green-only upload succeeds without a checkbox. Missing tracked duration with a valid bridge still needs acknowledgement. Missing or unreconciled bridge plus acknowledgement still yields unavailable speed. A material CSV 3 mismatch never changes CSV 2 or automatically invalidates an independently reconciled driver row. If a selected Skip creates a material difference, show that difference and require acknowledgement.

## Scenario coverage

The handoff cites §10 without reproducing it. These are the 21 scenario categories recovered from the earlier scorecard prompt, with new test IDs and concrete assertions. The later preview addendum is mandatory across S01–S07, S11, S16–S18 and S21.

| ID | Mandatory proof | Tasks |
|---|---|---|
| S01 | All three CSVs, shift-only success, unknown schema red, summary-only cannot fabricate activity | 7, 13, 25 |
| S02 | Reordered headers, BOM, optional and future columns automatic, missing required fields red with location | 7–8, 28 |
| S03 | Repeated file, renamed file, unchanged overlap and concurrent duplicate cause no second write | 9, 26 |
| S04 | Corrected history has before/after, yellow review, stable identity and one revision | 9, 25–27 |
| S05 | Ambiguous or unresolved active identity blocks, explicit Map / Archived / Skip resolves | 9, 25, 32 |
| S06 | Deactivated zero-shift row auto-skips, archived activity reconciles but cannot rank or schedule | 2, 9, 22, 32 |
| S07 | Blank duty inputs and incomplete note yield 99 duty vs 104 drive, no forced manager work | 8, 10, 13 |
| S08 | PT midnight, overnight, DST transition, ambiguous local time, start-date inclusion | 8, 12 |
| S09 | Same-day shifts coexist, ambiguous corrections blocked, secondary departure not included twice | 9, 12 |
| S10 | Durations above 24 hours and exact second inputs survive parse, sum and rendering | 8, 13, 29 |
| S11 | Ratio of totals, precision, rounding limits, valid and invalid bridges, missing tracked yellow | 11, 13, 25 |
| S12 | Revert inserts and updates, retain manual edits, reject later conflicting versions, retry safely | 16, 26–27 |
| S13 | Excused versus unexcused absence, late, cancellation and operational event. One source, independent flags and durable audit | 14–18, 34, 38 |
| S14 | Tier precedence even if lower tier has a perfect score, grace, bounds, reliability ties and pin scope | 1, 21, 40 |
| S15 | Minimum n is per metric. Renormalize, zero-spread and no eligible data cases | 10–11, 21 |
| S16 | Missing duty, missing telemetry and missing eligible metric have different consequences | 8, 10–11, 21, 25 |
| S17 | Correction changes shadow ranking as predicted. Off stays legacy. Historical snapshots never drift | 22–27, 35 |
| S18 | Full grant/deny matrix, direct calls, logout, downgrade, exports and red/yellow bypass attempts | 4, 19, 26, 39 |
| S19 | Six real triggers, unchanged off-mode solves, shortage/rest, freezes, no-write failures, no historical rescheduling | 1, 22, 40 |
| S20 | Same safe preview/download, readable print layout, positive contents, negative private-data checks | 19, 31, 39, 43 |
| S21 | Import → review → scorecard → coaching → comparison → isolated activation → draft solve → undo, reload and verify | 33, 35–41, 43 |

## Verification protocol

**Every concern.** Read the decision and required proof for the cited acceptance IDs. Each task pairs the failure it prevents with the check that detects it. Only the current assignment’s listed files are writable. Treat paths relative to the current worktree. Re-grep affected interfaces and test imports before starting. If a contract, shared file or omitted caller needs work, pause the affected track and have the coordinator amend and revalidate the file assignment before resuming. One behavioral concern per commit with its callers and tests. Split mechanical preparation first. Use real local services, database, solver and Streamlit integration. Mock only external SMTP and Gemini. Use isolated fixtures and strict async tests. No fallback to production variables or real APIs. Do not use raw checks as a substitute for the receipt-producing runners.

**Command key.** From the worktree root in PowerShell, set `$kit = "$HOME/repos/agy-config/dev-kit"`. Use Python 3.12 for CI parity and Node 22 LTS satisfying the board manifest. Each task’s **P1** expands to the first scoped Green command below using every listed Python path. Put those paths in `$files` and the relevant test paths in `$tests` as PowerShell arrays. **P2** is the entire branch Python gate. **Full** adds frontend, smoke, integrated evidence and independent review. Check each exit immediately. Stop on nonzero, repair the cause and rerun the affected proof. Never copy another worktree’s receipts.

```powershell
# Bug or guard proof before repair. An assertion must fail for the intended reason.
python -B "$kit/skills/verify-python-build/scripts/run_checks.py" --expect-red @tests
# P1 after each concern, including the modified source and direct tests
python -B "$kit/skills/verify-python-build/scripts/run_checks.py" @files
# P2 after the changes are committed on the feature branch
$base = '62eecbbdfd94b42c8f013a79476d1bfe5081b996'
$py = @(git diff --name-only --diff-filter=ACMRT $base HEAD -- '*.py')
python -B "$kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check @py
# Full frontend from its own package root, including CI-equivalent build and audit
Push-Location src/ui/interactive_board/frontend
try {
  python -B "$kit/skills/verify-ts-build/scripts/run_ts_checks.py" --full-suite --format-check --security --build --audit
  if ($LASTEXITCODE -ne 0) { throw 'Board gate failed' }
} finally { Pop-Location }
git diff --exit-code HEAD -- src/ui/interactive_board/frontend/build/
python -B "$kit/hooks/_evidence.py" check
python -B "$kit/hooks/_receipt.py" check --scoped
```

**Scope of command keys.** P1 and P2 are verification stages, separate from ranking Stages 1 and 2. For all waves each worker runs P1 per change. The coordinator owns P2 at the integrated handoff. No developer task may declare the milestone reviewed. Full verification by the builder ends before the independent reviewer starts.

P1 includes compile/import, lint, type checking and relevant tests. Test files must actually exercise each changed producer. New capabilities start with a failing behavioral assertion once their interface is importable. Characterizations and audit-only work instead prove the check can detect a known wrong result. Red collection errors or missing dependencies do not count. For docs-only edits check links and run `validate_roadmap.py` on roadmap changes. For changed frontend sources use scoped `run_ts_checks.py` from the package, rebuild tracked assets and commit them with the change. With no frontend edits still run the Full frontend gate. Log setup, skipped tests and audit connectivity truthfully. Run `_evidence.py check` and `_receipt.py check --scoped` at P2 handoff after all required stacks. No skipped tools, waived checks, evidence reuse on final verification or diluted assertions.

**Parallel joins.** Use one native coordinator with two authors and a shared read-only verifier at each parallel wave. Keep one repository, separate clean worktrees and branches from the same recorded SHA. Confirm actual models, distinct import paths, dependencies, separate scratch databases and caches before edits. Never copy credentials. Give each worker only the assigned tasks and relevant invariant sections. No cross-track imports, shared mutable state, docs edits or opportunistic cleanup. The coordinator alone integrates.

- W3 freezes `src/performance_models.py`, `src/models.py`, `src/auth.py`, `src/database.py`, `src/ranking_engine.py`, 0005 and the four fixture files. W7 adds both stores, engines, service, ranking and export modules, prompt, app.py and existing UI to the frozen set. Only declared track files are writable.
- Each author returns base/tip, actual model, changed paths, tests, raw `git diff <base> -- <frozen-paths>` including explicit empty output, and risks. The verifier reruns it, compares `git diff --name-only <base>..HEAD` to ownership, checks untracked files and directly inspects test strength and local collaborators. Allow one targeted return per track. Stop the join on an unresolved defect.
- Record cleared tips before sequential integration A then B. Recheck scope, conflicts and receipts on the merged tree. Run merged P2 plus evidence. W3 immediately proves the real parser/engine join in Task 13. W7 exercises all view imports and real renderers before wiring. On interruption resume only from a verified checkpoint. If isolation is unavailable before launch, explicitly serialize the same scopes and keep the same gates.
- At each chat boundary or integrated wave append a concise `docs/HANDOFF.md` delta with base/tip, files, per-commit +/−, public contracts, actual model or unverified, counts, skips, remaining risks and next task. Commit the handoff separately and check scoped receipts before the next launcher. Do not treat handoff prose as proof.

**Final application checks.** Use an isolated local app and synthetic data on the exact candidate. Exercise desktop and a measured width below 640 CSS pixels, actual visible tab changes, Live right-click and touch, staged edits, static fallback, degraded DB then healthy retry, printed layout and all four navigation origins. Measure a repeat weekly update from opening the uploader with available files and saved mappings until durable success after reload. Record time, input count and any exception handling separately. Do not infer a two-minute pass from unit tests. Keep browser evidence separate from in-process AppTest.

Use the 7-vehicle, 18-driver, 14-day synthetic benchmark with the configured 15-second solver budget and 30-second DB command timeout. Check bounded query counts and no per-driver fan-out. Verify coverage before weekend rest before lower objectives, Tier 2 soft cap, floor then soft minimum, rank targets and preferences. Check strict-target on/off, actual cases where coverage must win, weekend rest can be preserved, top-down surplus, bottom-up cuts, base/locked ceilings, six-day and qualification limits, Pass 2 isolation, manual edits and frozen days. Check OPTIMAL for small deterministic fixtures. Never infer strict priority across all weighted lower terms from coefficient size or optimality from FEASIBLE. No mutation of live assignments or metadata 1 on INFEASIBLE, TIMEOUT or MODEL_INVALID.

**Decision and recovery.** The two earlier independent regressions were fixed on this lineage by `65ee2a2` and `fee1491`. Keep the original failure tests and add analogues at every new multi-write and stale-decision boundary. Use the independent D-013a weekend-rest cases where available. Preserve the oracle and report any obsolete harness lookup separately. Pin the final HEAD and tree after the last handoff commit. Store final captures and review outside tracked source to avoid moving that target. Rerun gates and capture walkthroughs on this exact revision. One clean reviewer first uses the blind diff, roadmap and invariants. Freeze findings before reading handoff history. Add follow-up disposition separately. A missing server guard, material data loss, incorrect ranking, failing required check or missing necessary proof blocks readiness. Return only cited defects for one focused repair, rerun affected controls plus full gates and independently review the delta. Leave unresolved defects **Blocked**. Record the owner’s A1–A10 decision only when actually given. No autonomous merge, activation or deploy.

## Wave 1: Freeze behavior and contracts (Sequential - 2 chats)

### Chat 1A: Legacy observations and fixed examples

**Model:** Gemini 4 Neon (Medium) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Historical only. Do not execute. Wave 1 / Chat 1A / Tasks 1-2 from @docs/ROADMAP.md with @docs/INVARIANTS.md and @docs/HANDOFF.md.
Completed gate for historical reference only. Exit gate is P1 · independent baselines.
```

#### Task 1: Freeze legacy behavior before touching inputs *(Done)*

- **Model:** Gemini 4 Neon (Medium) - ranking defaults and snapshot contract
- **Files:** `tests/test_ranking_engine.py`, `tests/test_ranking_store.py`, `tests/test_ranking_e2e_scenarios.py`
- **Serves:** A6, A7
- **Outcome & Guardrails:** Characterize defaults, customized and untouched legacy seeds, median, tier/grace, pins, both loaders, flags and roster membership at the base. Preserve D-013 and existing floor-save and Quick-Log regressions.
- **Verification:** P1. Record golden inputs and results on the original tree. Perturb one expected rank to demonstrate detection, then restore the oracle.

#### Task 2: Lock the independent reconciliation inputs *(Done)*

- **Model:** Gemini 4 Hydrogen (High) - fixture drift could hide a scoring error
- **Files:** `tests/fixtures/scorecards/drivers.csv`, `tests/fixtures/scorecards/shifts.csv`, `tests/fixtures/scorecards/hub.csv`, `tests/fixtures/scorecards/expected.json`, `tests/test_scorecard_fixture.py`
- **Serves:** A2, A4
- **Outcome & Guardrails:** Install the supplied synthetic files unchanged. Verify the arithmetic above using a test-only reader with no application imports. Treat the baseline oracle as read-only for subsequent authors.
- **Verification:** P1. Remove one boundary filter, average percentages or drop incomplete-duty rows from drive. Each wrong result must fail.

### Chat 1B: Shared types and security boundary

**Model:** Gemini 4 Neon (Medium) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Historical only. Do not execute. Wave 1 / Chat 1B / Tasks 3-4 from @docs/ROADMAP.md with @docs/INVARIANTS.md and @docs/HANDOFF.md.
Completed gate for historical reference only. Exit gate is P2 · shared types and authorization.
```

#### Task 3: Freeze typed cross-track contracts *(Done)*

- **Model:** Gemini 4 Neon (Medium) - shared identities, time and privacy semantics
- **Files:** `src/performance_models.py`, `tests/test_performance_models.py`
- **Serves:** A2, A4, A5, A6, A8
- **Outcome & Guardrails:** Specify typed input, rows, summary provenance, per-metric eligibility, snapshots, redacted DTO, preview issue severity and fingerprint. Preserve unknown versus zero and UTC versus PT date.
- **Verification:** P1, then Stage 2 at handoff (shared types and authorization). Reject malformed units, impossible intervals, negative or nonfinite values and untyped records. Import without UI or DB.

#### Task 4: Fail closed on implicit authority and role changes *(Done)*

- **Model:** Gemini 4 Neon (Medium) - privileged session lifecycle
- **Files:** `src/auth.py`, `src/schedule_manager.py`, `tests/test_auth.py`, `tests/test_ui_auth_gate.py`
- **Serves:** A8
- **Outcome & Guardrails:** Expose a reusable explicit-manager check for new services without changing legacy callers. Register every new prefix and both purge paths before widgets exist.
- **Verification:** P1, then Stage 2 at handoff (shared types and authorization). None with ambient manager, public, PIN driver and expired user fail. Manager passes. Seed private uploader, download and navigation state then demote.


## Wave 2: Expand storage (Sequential - 2 chats)

### Chat 2A: ORM parity

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Historical only. Do not execute. Wave 2 / Chat 2A / Task 5 from @docs/ROADMAP.md with @docs/INVARIANTS.md and @docs/HANDOFF.md.
Completed gate for historical reference only. Require Task 5 P1 and independent inspection; run P2 diagnostically in a disposable worktree at the Task 5 commit and record failures. Only the isolated Task 6 migration owner may proceed if the verifier proves every failure is due solely to the pending 0005 against tests/test_migrations.py line 1600; otherwise block on any failure. Hold Task 5 open until Task 6 passes combined P2, receipts and all migration proofs.
```

#### Task 5: Define the ORM expansion *(Done)*

- **Model:** Gemini 4 Neon (High) - coupled constraints and roster replacement
- **Files:** `src/database.py`, `tests/test_performance_schema.py`, `tests/test_persistence.py`
- **Serves:** A1, A5, A6
- **Outcome & Guardrails:** Define all 12 tables and additive columns in the 0005 design. Keep existing singleton IDs and ledger checks. Match scalar precision and defaults across creation paths.
- **Verification:** P1 and independent inspection, plus diagnostic P2 in a disposable worktree at the Task 5 commit with recorded failures (tests/test_migrations.py line 1600 compares migrated head to all ORM metadata before 0005 exists; only the isolated Task 6 owner may proceed if the verifier proves every failure is due solely to pending 0005, otherwise block; hold Task 5 open until combined Task 5+6 P2, receipts and migration proofs pass). Insert valid and invalid rows, soft-delete a parent, reload the roster and verify historical data and mappings survive.

### Chat 2B: Reversible migration

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Confirm the verifier proved every Task 5 diagnostic P2 failure is due solely to the pending 0005; otherwise stop and block.
Historical only. Do not execute. Wave 2 / Chat 2B / Task 6 from @docs/ROADMAP.md with @docs/INVARIANTS.md and @docs/HANDOFF.md. Read @.agents/skills/safe-db-migration/SKILL.md first.
Pin historical 0004 tests to their intended revision and separately require full current ORM parity at head while preserving every assertion and applied migration. Completed gate for historical reference only. Exit gate is combined Task 5 + Task 6 P2, receipts and all migration proofs before closing Wave 2 or starting Wave 3.
```

#### Task 6: [isolated] Migrate 0004 safely *(Done)*

- **Model:** Gemini 4 Neon (High) - two dialects and online DDL lock hazards
- **Files:** `alembic/versions/0005_driver_performance_scorecards.py`, `tests/test_migrations.py`, `tests/test_neon_integration.py`
- **Serves:** A1, A10
- **Outcome & Guardrails:** Read the migration checklist. Implement the forward delta and dependency-reversed downgrade. Keep revision IDs distinct from filenames. Reject incompatible precreated structures.
- **Verification:** P1, then combined Task 5 + Task 6 P2, receipts and all migration proofs before closing Tasks 5–6 or starting Wave 3 (isolated DDL and restore). Pin historical 0004 tests to their intended revision and separately require full current ORM parity at head, preserving every assertion and applied migration. Run every migration proof above including a real isolated PG schema, offline SQL and SQLite. Compare ORM and DB, timeouts, head, restore and legacy rows.


## Wave 3: Parallel pure modules (Parallel - 2 tracks)

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
/swarm Historical only. Do not launch Wave 3 of @docs/ROADMAP.md under @docs/INVARIANTS.md and @docs/HANDOFF.md.
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure. Record the clean base SHA before dispatch.
- Track A (workspace: share, model: Gemini 4 Neon (Medium)): Tasks 7-9.
- Track B (workspace: share, model: Gemini 4 Neon (Medium)): Tasks 10-12.
Use one shared read-only @verifier. Follow Parallel joins, verify raw frozen-file diffs, checkpoint cleared tips and merge sequentially. Run integrated P2 and evidence. Only the coordinator writes the handoff. Stop before Wave 4.
```

### Track A - CSV ingestion

#### Task 7: Detect, bound and sanitize each CSV *(Done)*

- **Model:** Gemini 4 Neon (Medium) - untrusted uploads and private columns
- **Files:** `src/samsara_csv.py`, `tests/test_samsara_csv.py`
- **Serves:** A2, A8
- **Outcome & Guardrails:** Recognize the three header signatures from §4.1, BOM and future aliases. Enforce limits before expansion. Never store address columns. Emit row and field for red parse errors.
- **Verification:** P1. Coordinator runs Stage 2 after merge for calculation integrity. Rename files, reorder fields, duplicate headers, add unknown columns, inject malformed UTF-8, quotes, formulas and canaries. Check limit and limit+1.

#### Task 8: Parse Pacific shifts without inventing observations *(Done)*

- **Model:** Gemini 4 Neon (Medium) - DST and incomplete-record distinctions
- **Files:** `src/samsara_csv.py`, `tests/test_samsara_csv.py`
- **Serves:** A2, A4
- **Outcome & Guardrails:** Parse strict seconds, >24h totals, percentages, optional IDs, offset timestamps and overnight legacy times. Missing duty fields generate a blue quality code. Missing tracked duration generates yellow.
- **Verification:** P1. Coordinator runs Stage 2 after merge for calculation integrity. Exercise both DST folds, gap, blanks, incomplete note, corrupt time, overnight and zero tracked time. Assert exact reported field and row.

#### Task 9: Classify identities and corrections *(Done)*

- **Model:** Gemini 4 Neon (Medium) - ambiguous keys can overwrite a different shift
- **Files:** `src/samsara_csv.py`, `tests/test_samsara_matching.py`
- **Serves:** A2, A3
- **Outcome & Guardrails:** Return deterministic candidate sets, skip reasons, unchanged keys and before/after modifications. Normalize aliases with the existing helper. No automatic active profile creation or summary-driven writes.
- **Verification:** P1. Coordinator runs Stage 2 after merge for calculation integrity. Test stable ID, collisions, two same-day segments, changed start, later ID adoption, overlapping exports and a deactivated driver with actual shifts.

### Track B - Pure metrics

#### Task 10: Reduce raw and eligible productivity *(Done)*

- **Model:** Gemini 4 Neon (Medium) - denominators differ by metric
- **Files:** `src/performance_engine.py`, `tests/test_performance_engine.py`
- **Serves:** A4, A5
- **Outcome & Guardrails:** Compute raw, adjusted and target-capped drive, duty, break, target and short counts in seconds. Apply independent exception masks once with complete reason lists.
- **Verification:** P1. Coordinator runs Stage 2 after merge for calculation integrity. Test 104/99, ±1 second thresholds, 435+315 minute cap, any two reasons on one shift, excusal reversal and a changed target.

#### Task 11: Resolve speed provenance and summary differences *(Done)*

- **Model:** Gemini 4 Neon (Medium) - wrong denominator can reverse a ranking
- **Files:** `src/performance_engine.py`, `tests/test_performance_speed.py`
- **Serves:** A2, A4, A6
- **Outcome & Guardrails:** Compute pooled speed, exact-window summary eligibility and unavailable status. Compare per-driver and hub projections with summary values using the explicit tolerance rules.
- **Verification:** P1. Coordinator runs Stage 2 after merge for calculation integrity. Prove 0.40% versus 0.41%, exact first, invalidated bridge, zero numerator, partial coverage, rounding at both limits and material count changes.

#### Task 12: Compute comparable hub and driver periods *(Done)*

- **Model:** Gemini 4 Neon (Medium) - time windows and roster populations differ
- **Files:** `src/performance_engine.py`, `tests/test_performance_periods.py`
- **Serves:** A4, A9
- **Outcome & Guardrails:** Add attendance and cancellation summaries, driver/shift drill-downs, first qualifying delay, equal preceding PT periods, n, latest data date, stale or incomplete coverage and trends.
- **Verification:** P1. Coordinator runs Stage 2 after merge for calculation integrity. Check archived and switched drivers, −90/+180 limits and just outside, noon, secondary segments, partial periods, no prior data and zero denominators.


## Wave 4: Unify protected records (Sequential - 3 chats)

### Chat 4A: Reconciliation and attendance inputs

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Historical only. Do not execute. Wave 4 / Chat 4A / Tasks 13-15 from @docs/ROADMAP.md with @docs/INVARIANTS.md and @docs/HANDOFF.md.
Completed gate for historical reference only. Exit gate is P2 · historical ledger writes.
```

#### Task 13: Prove the parser and engine work together *(Done)*

- **Model:** Gemini 4 Neon (Medium) - independent modules can disagree on units
- **Files:** `tests/test_performance_reconciliation.py`
- **Serves:** A2, A4, A8
- **Outcome & Guardrails:** Feed all three supplied CSVs and CSV 2 alone through the merged public pure APIs. Compare IDs, all totals, bridge provenance, validation state and quality codes with independent expectations.
- **Verification:** P1, then Stage 2 at handoff (historical ledger writes). Run the actual two modules together. Change a summary, recompute without denominators and confirm raw totals stay fixed.

#### Task 14: Capture optional cancellation details *(Done)*

- **Model:** Gemini 4 Neon (High) - existing ledger writes, conflicts and redaction
- **Files:** `src/swap_routes.py`, `tests/test_swap_routes.py`, `tests/test_role_enforcement.py`
- **Serves:** A5, A8
- **Outcome & Guardrails:** Extend call-out commands and CallOutRecordResponse, preserving existing positional callers and manager-only fields. Keep retained and vacated attribution, date lookup and stale conflict guards.
- **Verification:** P1, then Stage 2 at handoff (historical ledger writes). Log without details and with zero/positive notice. Reject negative values. Verify private fields are None in each non-manager response and no new email fields appear.

#### Task 15: Capture optional verified tardiness *(Done)*

- **Model:** Gemini 4 Neon (High) - two sessions can overwrite classification
- **Files:** `src/attendance_service.py`, `tests/test_persistence.py`, `tests/test_availability_and_callout_ui.py`
- **Serves:** A5, A8
- **Outcome & Guardrails:** Persist arrival and late minutes on the existing row. Preserve latest classification, explicit reclassification and selected-day reads outside the rolling analytics range.
- **Verification:** P1, then Stage 2 at handoff (historical ledger writes). Use two sessions, past and future dates, both filters and duplicate clicks. Reject stale repeats and negative minutes. Preserve legacy quick entry.

### Chat 4B: Repair exceptions, reads and coaching before acceptance

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Wave 4 / Chat 4B / Tasks 16-18 are implemented and HELD. Read @docs/ROADMAP.md with @docs/INVARIANTS.md and @docs/HANDOFF.md. Dispatch only the next R row in @docs/SCORECARD_STEPS.md. No Task 19 until acceptance.
Use the receipt and scope checks, independent diff approval and P2 for protected reads and writes. Close 4B only after R15.
```

#### Task 16: Repair exception identity and shared time handling

- **Model:** Gemini 4 Neon (High) - actor history and concurrent reclassification
- **Files:** `src/performance_store.py`, `tests/test_performance_exceptions.py`, `src/performance_service.py`, `src/attendance_time.py`, `src/attendance_service.py`, `src/swap_routes.py`, `tests/test_persistence.py`
- **Serves:** A3, A5, A8
- **Outcome & Guardrails:** Preserve five exclusion flags, soft deletion, manager guards, version locks and immutable history. Re-link one exception to exactly one shift and keep existing incident ownership and time semantics.
- **Verification:** R01, R02, R03, R05. P1, then Stage 2 at handoff (protected reads and manual records). Check every default, custom reason, double exclusion, stale reclassification, disabled parent and audit failure. Reopen in a second connection.

#### Task 17: Share verified attendance and bound manager reads

- **Model:** Gemini 4 Neon (Medium) - joined ledgers, archives and background execution
- **Files:** `src/auth.py`, `src/ranking_store.py`, `src/performance_store.py`, `tests/test_auth.py`, `tests/test_ranking_store.py`, `tests/test_performance_exceptions.py`, `tests/test_schedule_ledger_store.py`, `src/schedule_ledger_store.py`, `tests/test_performance_service.py`, `tests/test_persistence.py`, `tests/test_performance_reviews.py`, `src/performance_service.py`
- **Serves:** A4, A5, A8
- **Outcome & Guardrails:** Preserve the existing read contract while both stores consume the same schedule facts. Report malformed rows safely, keep roster and history distinct, and limit reads to the use case.
- **Verification:** R04, R06, R07, R08, R09, R10, R11, R12, R13, R14. P1, then Stage 2 at handoff (protected reads and manual records). Test active, stacked and archived blocks, date-level duplicates, linked exceptions, request versus absence, empty windows, query counts and a true background thread.

#### Task 18: Limit review and coaching reads to the selected employee

- **Model:** Gemini 4 Neon (High) - immutable history with optional linked writes
- **Files:** `src/performance_store.py`, `src/performance_service.py`, `tests/test_performance_reviews.py`, `tests/test_performance_service.py`
- **Serves:** A5, A8
- **Outcome & Guardrails:** Support dated coaching, three statuses, objectives, confidential notes, follow-up and optional attached review in one transaction. Save standalone review KPIs from the same projection.
- **Verification:** R15. P1, then Stage 2 at handoff (protected reads and manual records). Read old reviews after corrections, policy and objective edits. Fail the second write, reject stale edits and check no partial attachment or unauthorized read.

### Chat 4C: Employee print boundary

**Model:** Gemini 4 Neon (Medium) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Coordinate Wave 4 / Chat 4C / Task 19 from @docs/ROADMAP.md with @docs/INVARIANTS.md and @docs/HANDOFF.md.
Authorize one row from @docs/SCORECARD_STEPS.md at a time. Check scope, review, commit and record the handoff. Exit gate is P2 · confidential export.
```

#### Task 19: Project a safe one-on-one document

- **Model:** Gemini 4 Neon (Medium) - sensitive data crosses the browser boundary
- **Files:** `src/performance_service.py`, `src/scorecard_export.py`, `tests/test_scorecard_export.py`
- **Serves:** A5, A8, A9
- **Outcome & Guardrails:** Guard download and preview, construct the restricted employee DTO and render escaped self-contained print HTML. Pass exactly the same HTML bytes to both paths.
- **Verification:** 19a, 19b. P1, then Stage 2 at handoff (confidential export). Assert positive sections, no scripts or remote fetches and no manager-only or other-driver canaries anywhere in the HTML including attributes and user text.


## Wave 5: Connect ranking inputs (Sequential - 2 chats)

### Chat 5A: Policy, evaluation and both DB loaders

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Coordinate Wave 5 / Chat 5A / Tasks 20-22 from @docs/ROADMAP.md with @docs/INVARIANTS.md and @docs/HANDOFF.md.
Authorize one row from @docs/SCORECARD_STEPS.md at a time. Check scope, review, commit and record the handoff. Exit gate is P2 · solver input contract.
```

#### Task 20: Round-trip policy without silent resets

- **Model:** Gemini 4 Neon (Medium) - field-by-field reconstruction and legacy seeding
- **Files:** `src/ranking_store.py`, `src/ranking_engine.py`, `tests/test_ranking_store.py`, `tests/test_ranking_engine.py`, `src/ui/rankings_tab.py`, `tests/test_rankings_tab_ui.py`
- **Serves:** A1, A6
- **Outcome & Guardrails:** Propagate every setting through read-only defaults, ORM conversions, validation, update, acknowledgement and save constructors. Fence activation from generic saves. Keep legacy weights intact.
- **Verification:** 20a, 20b. P1, then Stage 2 at handoff (solver input contract). Set nondefaults for every field, save unrelated changes, reload, then inspect empty, historical and customized databases.

#### Task 21: Introduce the scorecard input path

- **Model:** Gemini 4 Neon (High) - ranking math and per-driver denominators
- **Files:** `src/ranking_engine.py`, `tests/test_ranking_engine.py`, `tests/test_scorecard_ranking.py`
- **Serves:** A4, A6, A7
- **Outcome & Guardrails:** Branch only at scorecard input selection. Preserve existing stage 1, comparison order, ties, pins, solver contract and legacy imputation. Expose included/skipped contributions and neutral 50.
- **Verification:** 21a, 21b. P1, then Stage 2 at handoff (solver input contract). Prove 86.25, 50.0, cap, exact gate boundaries, reversed performance across tiers, inactive outlier, manual pin scope, no availability or departure effect.

#### Task 22: Unify bundle and live solve inputs

- **Model:** Gemini 4 Neon (High) - two async loaders and six downstream paths
- **Files:** `src/ranking_store.py`, `src/performance_store.py`, `tests/test_ranking_store.py`, `tests/test_scorecard_solve_inputs.py`
- **Serves:** A6, A7, A8
- **Outcome & Guardrails:** Use one explicit-manager same-session adapter in compute_live_ranking_snapshots_db and load_rankings_bundle_db. Never read UI state, mutate on preview or substitute stale values on DB failure.
- **Verification:** 22a, 22b. P1, then Stage 2 at handoff (solver input contract). Compare both results with identical as-of, active/archive, enabled/disabled, unseeded and custom policy data. Use a worker thread and real SQLite.

### Chat 5B: Comparison and immutable config history

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Coordinate Wave 5 / Chat 5B / Tasks 23-24 from @docs/ROADMAP.md with @docs/INVARIANTS.md and @docs/HANDOFF.md.
Authorize one row from @docs/SCORECARD_STEPS.md at a time. Check scope, review, commit and record the handoff. Exit gate is P2 · explicit activation.
```

#### Task 23: Bind explicit activation to a reviewed comparison

- **Model:** Gemini 4 Neon (High) - stale and bypassed activation writes
- **Files:** `src/ranking_store.py`, `src/scorecard_comparison.py`, `tests/test_scorecard_activation.py`
- **Serves:** A3, A6, A8
- **Outcome & Guardrails:** Compute both modes on one data cut, expose per-metric reasons and require a current manager-bound comparison for off→on. Keep activation unreachable from UI until snapshot atomicity passes.
- **Verification:** 23a, 23b. P1, then Stage 2 at handoff (explicit activation). Keep activation inaccessible until Task 24. Reject direct flag writes, cross-user confirmation and changed policy, roster, data or exceptions. Compare shadow against a subsequent isolated activation.

#### Task 24: Commit configuration with ranking history

- **Model:** Gemini 4 Neon (High) - snapshot failure must roll back a multi-table edit
- **Files:** `src/ranking_history_store.py`, `src/ranking_store.py`, `tests/test_ranking_snapshot_history.py`, `tests/test_rankings_tab_ui.py`, `src/scorecard_comparison.py`, `tests/test_scorecard_activation.py`
- **Serves:** A3, A6, A8
- **Outcome & Guardrails:** Append one immutable ranking snapshot for every config mutation and activation in the owning transaction. Include metric CRUD, bulk edits and override changes. Reuse the same writer for imports.
- **Verification:** 24a, 24b, 24c. P1, then Stage 2 at handoff (explicit activation). Fail the final snapshot, prove no partial policy or metric changes from a fresh session. Check successful edit, duplicate/no-op, rollback to legacy and point-in-time replay.


## Wave 6: Import and undo (Sequential - 2 chats)

### Chat 6A: Transactional import lifecycle

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Coordinate Wave 6 / Chat 6A / Tasks 25-27 from @docs/ROADMAP.md with @docs/INVARIANTS.md and @docs/HANDOFF.md.
Authorize one row from @docs/SCORECARD_STEPS.md at a time. Check scope, review, commit and record the handoff. Exit gate is P2 · batch integrity.
```

#### Task 25: Build a read-only three-tier import preview

- **Model:** Gemini 4 Neon (High) - source and policy races affect manager consent
- **Files:** `src/samsara_preview.py`, `src/samsara_import_store.py`, `tests/test_samsara_preview.py`, `src/scorecard_comparison.py`
- **Serves:** A2, A3, A6, A8
- **Outcome & Guardrails:** Combine mappings, accepted-row overlay, reconciliation and both-mode ranking changes. Classify red, yellow and green/blue issues, attach evidence and bind the exact reviewed state to the actor.
- **Verification:** 25a, 25b, 25c. P1, then Stage 2 at handoff (batch integrity). Exercise each issue alone and mixed, ±1/2/3 minutes and ±0.01/0.02/0.03 points, rank delta and summary bridge invalidation. Prove no business, mapping, seeding or snapshot write on preview.

#### Task 26: Commit an acknowledged import exactly once

- **Model:** Gemini 4 Neon (High) - concurrent commits and partial-write recovery
- **Files:** `src/samsara_import_service.py`, `src/samsara_preview.py`, `tests/test_samsara_commit.py`, `src/samsara_import_store.py`, `src/ranking_history_store.py`, `tests/test_neon_integration.py`
- **Serves:** A2, A3, A6, A8
- **Outcome & Guardrails:** Revalidate under canonical locks. Reject any red or stale/unacknowledged yellow. Commit sanitized provenance, mappings, rows, revisions, summaries, acknowledgement and snapshot atomically.
- **Verification:** 26a, 26b, 26c, 26d, 26e. P1, then Stage 2 at handoff (batch integrity). Race two submissions. Fail first, middle and final writes separately and reload. Check prior digest, visible data and counts. Then confirm success and no duplicate snapshots.

#### Task 27: Undo a batch without erasing later work

- **Model:** Gemini 4 Neon (High) - reversal can orphan manual classifications
- **Files:** `src/samsara_reversal.py`, `src/samsara_import_store.py`, `tests/test_samsara_rollback.py`, `src/ranking_history_store.py`
- **Serves:** A3, A5, A6
- **Outcome & Guardrails:** Reverse inserts and modifications only when after-images still agree. Preserve annotations, confirmed mappings, coaching and snapshots. Invalidate stale summaries and caches after success.
- **Verification:** 27a, 27b. P1, then Stage 2 at handoff (batch integrity). Exercise A then B then conflicting undo A. Undo B then A. Fail midway, retry, verify manual links, history, ranking recovery and no published edits.

### Chat 6B: Reusable export document

**Model:** Gemini 4 Neon (Medium) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Coordinate Wave 6 / Chat 6B / Task 28 from @docs/ROADMAP.md with @docs/INVARIANTS.md and @docs/HANDOFF.md.
Authorize one row from @docs/SCORECARD_STEPS.md at a time. Check scope, review, commit and record the handoff. Exit gate is P1 · schema contract.
```

#### Task 28: Pin the reusable export instructions

- **Model:** Gemini 4 Neon (Medium) - copyable prompt must match importer headers
- **Files:** `docs/SAMSARA_AI_EXPORT_PROMPT.md`, `tests/test_samsara_export_contract.py`
- **Serves:** A2, A9, A10
- **Outcome & Guardrails:** Publish the supplied prompt with precise three schemas and optional IDs, tracked duration, offset times, precision and non-inference rules. Keep one source for UI copy.
- **Verification:** 28a. P1. Compare the three literal header records with the parser. Test omitted optional fields and a reporting period without fabricated denominators.


## Wave 7: Parallel manager views (Parallel - 2 tracks)

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
/swarm Run Wave 7 of @docs/ROADMAP.md under @docs/INVARIANTS.md and @docs/HANDOFF.md.
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure. Record the clean base SHA before dispatch.
- Track A (workspace: share, model: Gemini 4 Neon (Medium)): Tasks 29-31.
- Track B (workspace: share, model: Gemini 4 Neon (High)): Tasks 32-34.
Assign one @docs/SCORECARD_STEPS.md row per track at a time. One shared read-only @verifier. Follow Parallel joins, check frozen diffs, checkpoint and merge A then B. Run integrated P2 and evidence. Coordinator records handoff. Stop before Wave 8.
```

### Track A - Overview and scorecard

#### Task 29: Render the hub comparison

- **Model:** Gemini 4 Hydrogen (High) - one read model keeps totals consistent
- **Files:** `src/ui/performance_overview_view.py`, `tests/test_performance_overview_view.py`
- **Serves:** A4, A9
- **Outcome & Guardrails:** Build the Hub Overview with searchable, filterable and sortable comparison, presets, prior-period deltas, coverage and trends. Return a driver selection to the router. Own perf_overview_ keys only.
- **Verification:** 29a, 29b. P1. Coordinator runs Stage 2 after merge for access and state isolation. Check AM/PM roster versus archived cutoff, no data, stale dates, exact pooled source and selected driver identity.

#### Task 30: Render a driver drill-down

- **Model:** Gemini 4 Neon (Medium) - links and filtered state can select the wrong shift
- **Files:** `src/ui/driver_scorecard_view.py`, `tests/test_driver_scorecard_view.py`
- **Serves:** A4, A5, A9
- **Outcome & Guardrails:** Show Attendance, Productivity, Safety, History and Coaching with raw, adjusted and credited values, n, badges, all explained shifts and one-click Add Reason / Excuse for short shifts. Own scorecard_ keys.
- **Verification:** 30a, 30b. P1. Coordinator runs Stage 2 after merge for access and state isolation. Change dates and driver repeatedly. Verify reason target identity, cancellation history, duty labels, delays and missing speed state. Never infer late arrival.

#### Task 31: Finish a one-on-one from the scorecard

- **Model:** Gemini 4 Neon (Medium) - private notes share a screen with employee output
- **Files:** `src/ui/driver_scorecard_view.py`, `src/ui/scorecard_coaching.py`, `tests/test_driver_scorecard_view.py`
- **Serves:** A5, A8, A9
- **Outcome & Guardrails:** Wire coaching state under coaching_, optional snapshot attachment, one-click frozen review, history, inline preview and print download. Disable unavailable actions on DB error.
- **Verification:** 31a, 31b. P1. Coordinator runs Stage 2 after merge for access and state isolation. Save and reload objectives and follow-up, compare a prior review, then inspect downloaded bytes for canaries. Change selected driver mid-form.

### Track B - Imports and exceptions

#### Task 32: Resolve a batch in one upload

- **Model:** Gemini 4 Neon (Medium) - mutable uploads can leak data across reruns
- **Files:** `src/ui/samsara_import_view.py`, `tests/test_samsara_import_view.py`
- **Serves:** A2, A8, A9
- **Outcome & Guardrails:** Add 1..N CSV dropzone, copyable prompt, normalized file types and Map / Archived / Skip resolution. Own samsara_ keys. Clear derived state after an input change.
- **Verification:** 32a, 32b. P1. Coordinator runs Stage 2 after merge for access and state isolation. Upload all files shuffled, resolve D18 as archived, switch an ambiguous mapping and confirm no roster creation, leaked raw bytes or forced duty action.

#### Task 33: Explain and apply the reviewed diff

- **Model:** Gemini 4 Neon (High) - operator consent must survive reruns safely
- **Files:** `src/ui/samsara_import_view.py`, `tests/test_samsara_import_view.py`, `src/ui/samsara_import_history.py`
- **Serves:** A2, A3, A6, A9
- **Outcome & Guardrails:** Render the three-tier contract, rank movement, before/after, expected/computed/delta, acknowledgement, commit, history and reversal. Reset consent on every changed preview. Never auto-submit.
- **Verification:** 33a, 33b, 33c. P1. Coordinator runs Stage 2 after merge for access and state isolation. Drive red → yellow → stale → fresh confirm and green-only. Check double-click, changed history, snapshot failure, reloaded status and blocked older undo.

#### Task 34: Manage incident eligibility in one place

- **Model:** Gemini 4 Neon (Medium) - duplicate entry and stale edits change attendance
- **Files:** `src/ui/performance_exceptions_view.py`, `tests/test_performance_exceptions_view.py`
- **Serves:** A4, A5, A9
- **Outcome & Guardrails:** Use perf_exc_ keys for unified attendance and operational list, fast entry, category defaults, five independent flags, exact linked shift, reason, reclassification, audit and soft delete.
- **Verification:** 34a, 34b. P1. Coordinator runs Stage 2 after merge for access and state isolation. Check intentional reclassification outside the rolling filter, two-session conflicts, independent flags and no second ledger row.


## Wave 8: Integrate the manager workflow (Sequential - 3 chats)

### Chat 8A: Ranking config, tab router and navigation

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Coordinate Wave 8 / Chat 8A / Tasks 35-37 from @docs/ROADMAP.md with @docs/INVARIANTS.md and @docs/HANDOFF.md.
Authorize one row from @docs/SCORECARD_STEPS.md at a time. Check scope, review, commit and record the handoff. Exit gate is P2 · cross-view state.
```

#### Task 35: Embed ranking controls with a reversible switch

- **Model:** Gemini 4 Neon (High) - legacy saves and preview caching can diverge
- **Files:** `src/ui/rankings_tab.py`, `tests/test_rankings_tab_ui.py`
- **Serves:** A6, A8, A9
- **Outcome & Guardrails:** Retain all tiers, custom stats, weights, imports, hard floors and overrides. Add starts, cutoff, sample, target, short threshold, weights, comparison, activation, deactivation and history. Clear affected memo after successful changes.
- **Verification:** 35a, 35b. P1, then Stage 2 at handoff (cross-view state). Test review, acknowledgement, a new import invalidating stale comparison, on/off and DB failure. Save a floor plus custom value and reject each write in turn.

#### Task 36: Replace the ninth tab and route manager views

- **Model:** Gemini 4 Neon (Medium) - visible routing and cache isolation
- **Files:** `app.py`, `src/ui/performance_tab.py`, `tests/test_performance_tab.py`, `tests/test_ui_auth_gate.py`
- **Serves:** A8, A9
- **Outcome & Guardrails:** Rename tab nine Performance & Rankings. Route Hub Overview, Driver Scorecards, Performance Exceptions, Samsara Imports & History and Performance & Ranking Config. Consume the navigation target before widget creation. Recover after DB errors and preserve Driver View.
- **Verification:** 36a, 36b. P1, then Stage 2 at handoff (cross-view state). Assert nine manager tabs, three driver tabs, selected driver and sub-view after rerun, role switch, hidden stale deep link and sanitized DB recovery.

#### Task 37: Open the right scorecard from each schedule

- **Model:** Gemini 4 Neon (Medium) - shared manager/driver UI boundary
- **Files:** `src/ui/individual_schedule.py`, `src/ui/performance_tab.py`, `tests/test_scorecard_navigation.py`, `src/ui/master_board.py`, `src/ui/availability_rules_tab.py`
- **Serves:** A8, A9
- **Outcome & Guardrails:** After separate format prep, add manager-only shortcuts from Individual, Master Board/roster and Availability. Wire Hub selection via router. Keep read-only board events, drag state and Driver payloads unchanged.
- **Verification:** 37p, 37a, 37b. P1, then Stage 2 at handoff (cross-view state). Measure actual clicks to visible selected content from all four sources, including a different prior selection. Test static fallback, PIN driver and stale target.

### Chat 8B: Quick-Log and cross-role privacy

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Coordinate Wave 8 / Chat 8B / Tasks 38-39 from @docs/ROADMAP.md with @docs/INVARIANTS.md and @docs/HANDOFF.md.
Authorize one row from @docs/SCORECARD_STEPS.md at a time. Check scope, review, commit and record the handoff. Exit gate is P2 · shared UI permissions.
```

#### Task 38: Keep both Quick-Logs and reciprocal links

- **Model:** Gemini 4 Neon (Medium) - optional data must not slow the existing flow
- **Files:** `src/ui/callout_stats_tab.py`, `src/ui/performance_tab.py`, `tests/test_availability_and_callout_ui.py`, `src/ui/board_dialogs.py`, `tests/test_board_dialogs.py`
- **Serves:** A5, A8, A9
- **Outcome & Guardrails:** Retain the Call-Out & Reliability Stats tab, link both ways and offer optional notice, scheduled start, arrival and minutes in both workflows. Keep existing stale, staged-edit and healthy-Live restrictions.
- **Verification:** 38a, 38b. P1, then Stage 2 at handoff (shared UI permissions). Log with and without optional fields, vacate and retain, test staged, Draft and Past rejection, second manager, quick reclassification and redacted broadcast.

#### Task 39: Exercise every protected surface after integration

- **Model:** Gemini 4 Neon (High) - UI hiding cannot certify server authorization
- **Files:** `tests/test_performance_rbac.py`, `tests/test_role_enforcement.py`, `tests/test_ui_auth_gate.py`, `tests/test_scorecard_privacy.py`
- **Serves:** A7, A8, A9
- **Outcome & Guardrails:** Parameterize the matrix against real services, all render/download paths, cached views, logout and role downgrade. Include quick-log payloads, XLSX, calendar, portal and email bodies.
- **Verification:** 39a, 39b. P1, then Stage 2 at handoff (shared UI permissions). Inspect actual serialized output and session contents. Revoke credentials and issue direct calls. Require zero private canary leaks and zero unauthorized changes.

### Chat 8C: Solver parity and full manager journey

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Coordinate Wave 8 / Chat 8C / Tasks 40-41 from @docs/ROADMAP.md with @docs/INVARIANTS.md and @docs/HANDOFF.md.
Authorize one row from @docs/SCORECARD_STEPS.md at a time. Check scope, review, commit and record the handoff. Exit gate is P2 · joined workflows.
```

#### Task 40: Prove solver parity on all six triggers

- **Model:** Gemini 4 Neon (High) - a green preview can mask a wrong schedule
- **Files:** `tests/test_scorecard_solver_paths.py`, `tests/test_ranking_e2e_scenarios.py`, `tests/test_mid_cycle_freeze.py`, `tests/test_solver.py`
- **Serves:** A6, A7, A10
- **Outcome & Guardrails:** Exercise state persistence, schedule manager, both Control Panel calls, sidebar and Draft Sandbox. Preserve legacy off, tier hierarchy, rank waterfall, weekend rest, frozen assignments and no writes on non-solutions.
- **Verification:** 40a, 40b. P1, then Stage 2 at handoff (joined workflows). Run both strict-target settings, counterexamples, pins, crew, six-day, fill-in, invalid/timeout and standard benchmark. Compare equal-input snapshots and persisted assignments.

#### Task 41: Replay the entire manager journey

- **Model:** Gemini 4 Neon (High) - the handoffs between components carry the highest risk
- **Files:** `tests/test_scorecards_e2e.py`, `tests/test_scorecards_failures.py`
- **Serves:** A2, A3, A4, A5, A6, A7, A8, A9
- **Outcome & Guardrails:** Use real CSV bytes, SQL, Streamlit, a second manager and the solver. Preview, acknowledge, commit, classify, coach, save, print, compare, correct, simulate activation, draft and reverse.
- **Verification:** 41a, 41b. P1, then Stage 2 at handoff (joined workflows). Exercise S01–S21 and preview transitions. Reload from a new connection after each failed write and control success. No production, real contacts or external calls.


## Wave 9: Prove the candidate (Sequential - 2 chats)

### Chat 9A: Operator guidance and exact-build evidence

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Coordinate Wave 9 / Chat 9A / Tasks 42-43 from @docs/ROADMAP.md with @docs/INVARIANTS.md and @docs/HANDOFF.md.
Authorize one row from @docs/SCORECARD_STEPS.md at a time. Check scope, review, commit and record the handoff. Exit gate is Full · both stacks and real application. Freeze and recheck the final SHA. Stop for an independent review.
```

#### Task 42: Document operator and recovery procedures

- **Model:** Gemini 4 Hydrogen (Medium) - readers must distinguish mode switch, undo and downgrade
- **Files:** `README.md`, `docs/SCORECARD_MANAGER_GUIDE.md`, `docs/SCORECARD_ARCHITECTURE.md`, `docs/DECISIONS.md`, `docs/INVARIANTS.md`
- **Serves:** A1, A6, A9, A10
- **Outcome & Guardrails:** Link operator workflow, exact formulas, alert tiers, review and reversal, protected data, activation, prior behavior, architecture and migration recovery. Preserve confirmed decisions and previous history.
- **Verification:** 42a, 42b. Operator walkthrough. Follow the guide from a fresh synthetic manager session. Verify links, migration revision names, thresholds, preview states and sample calculations against tests.

#### Task 43: Verify the integrated candidate

- **Model:** Gemini 4 Neon (High) - fresh evidence across UI, database and both stacks
- **Files:** `docs/HANDOFF.md`
- **Serves:** A1, A2, A3, A4, A5, A6, A7, A8, A9, A10
- **Outcome & Guardrails:** Pin a clean candidate SHA/tree. Run the complete verification protocol below. Record observed counts, timings, failures, skips, unverified dependencies, browser evidence and open issues separately.
- **Verification:** 43a. Full. No stale receipts or UI captures. If recording a handoff commit changes HEAD, rebind proof to the final SHA as specified. Keep reviewer independent.

### Chat 9B: Blind independent decision (5 blind slice chats + final cross-slice check)

**Model:** Gemini 4 Carbon (Medium) - independent cross-layer privacy and solver review beyond routine integration *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure.
Run Task 44 read-only adversarial-code-review for 62eecbbdfd94b42c8f013a79476d1bfe5081b996..HEAD as five blind fresh-chat slice reviews (44.1–44.5) followed by one fresh-chat final cross-slice check (44.6):
- For each slice (44.1–44.5), open a fresh read-only chat starting ONLY with @docs/ROADMAP.md, @docs/INVARIANTS.md, `git diff --name-status 62eecbbdfd94b42c8f013a79476d1bfe5081b996..HEAD`, and the blind diff for that slice (via `blind_diff.py 62eecbbdfd94b42c8f013a79476d1bfe5081b996` or read-only `git diff --no-color 62eecbbdfd94b42c8f013a79476d1bfe5081b996..HEAD -- <slice paths>`, excluding `docs/HANDOFF.md` and `docs/archive/HANDOFF-*.md`). Trace callers outside the slice and record an independent Ship/Block verdict (outside tracked files) BEFORE seeing builder summaries, `docs/HANDOFF.md`, or other slice reviews.
- Any Block holds release. After repairs on a new frozen SHA, rerun every affected slice blindly at the new SHA.
- Once 44.1–44.5 all record Ship (with every repair-affected slice rerun blindly on the latest frozen SHA), run 44.6 in a fresh read-only chat to verify cross-slice integration, confirm unaffected prior Ship verdicts have zero overlap with any repair delta, verify 100% changed-file coverage, run fresh Stage 2 for both stacks without reuse, confirm `_evidence.py check`, and emit the final Ship/Block recommendation. No edits or release actions.
```

#### Task 44: [isolated] Read-only adversarial-code-review

- **Model:** Gemini 4 Carbon (Medium) - independent judgment across privacy, data loss and solver behavior over a routine integration review
- **Files:** Read-only review of the frozen range across five blind slices plus one final cross-slice check. No file edits.
- **Serves:** A10
- **Outcome & Guardrails:** Split the frozen base-to-candidate diff into five blind, read-only fresh-chat reviews (`44.1`–`44.5`). Each reviewer inspects its slice with no builder summaries or other reviews on entry, traces affected callers outside its area, and records an independent Ship or Block verdict before seeing prior records. Any Block holds release; after repairs, rerun affected slices blindly, then run one final fresh-chat check (`44.6`) that all parts work together. No edits.
- **Verification:** Full. Each slice runs its scoped checks and counterexamples read-only; once all five record Ship (with every repair-affected slice rerun on the final SHA), the final cross-slice check runs fresh Stage 2 independently for both stacks without reuse, verifies `_evidence.py check`, `_receipt.py check --scoped`, and independent oracles, and maps A1–A10 to candidate behavior. Owner alone decides release.

##### Task 44 Blind Review Split (5 Fresh Chats + Final Check)

| Slice | Fresh-chat focus | Primary diff scope (read-only) | Cross-slice callers to trace | Checks |
|---|---|---|---|---|
| **44.1** | Migration, database and locking | `src/database.py`, `alembic/versions/0005_driver_performance_scorecards.py`, `src/performance_store.py`, `src/schedule_ledger_store.py`, `src/ranking_history_store.py`, `src/attendance_time.py`, `src/attendance_service.py`, `src/swap_routes.py`, and their persistence/migration/Neon tests | D-008 lock ordering (`SystemConstraintParamsORM(1)` first), flush-only store callers in `performance_service`, `samsara_import_service`, `samsara_reversal`, `ranking_store`, and `0001..0004` preservation / `0004 -> 0005 -> 0004 -> 0005` + restore | A1, A3, A5, A10 |
| **44.2** | Import, commit and reversal | `src/samsara_csv.py`, `src/samsara_preview.py`, `src/samsara_import_store.py`, `src/samsara_import_service.py`, `src/samsara_reversal.py`, `docs/SAMSARA_AI_EXPORT_PROMPT.md`, `tests/fixtures/scorecards/`, and all Samsara CSV/matching/preview/commit/rollback/export-contract tests | UI callers in `samsara_import_view` / `samsara_import_history`, consent & snapshot hooks in `scorecard_comparison` / `ranking_history_store`, exception preservation in `performance_store`, and post-commit cache epoch invalidation | A2, A3, A10 |
| **44.3** | Scoring, ranking and solver | `src/performance_models.py`, `src/performance_engine.py`, `src/performance_service.py` (scoring/aggregation seams), `src/ranking_engine.py`, `src/ranking_store.py`, `src/scorecard_comparison.py`, `src/schedule_manager.py`, scoring/ranking/activation/solver tests, and `test_d013a_weekend_rest.py` | UI callers in `rankings_tab`, `performance_overview_view`, `driver_scorecard_view`, import ranking-impact preview/commit, default `use_scorecard_ranking_inputs=False`, worker-thread isolation, and all six solver trigger paths | A4, A6, A7, A10 |
| **44.4** | Permissions, privacy and print | `src/auth.py`, `src/scorecard_export.py`, `src/performance_service.py` (auth & print seams), `app.py` (entry gate, role routing, session purge), and auth/RBAC/export/privacy/UI-auth-gate tests | Every privileged store/service/UI entry point across `src/` and `src/ui/`, logout & role downgrade purges, PIN-verified Driver Individual Schedule, `.ics`/`.xlsx`/Swap Portal/email/broadcast payloads, and preview vs downloaded print HTML bytes | A8, A10 |
| **44.5** | Manager screens and the full weekly journey | `app.py` (9/3 tab layout & routing), `src/ui/performance_tab.py`, `src/ui/performance_overview_view.py`, `src/ui/driver_scorecard_view.py`, `src/ui/scorecard_coaching.py`, `src/ui/samsara_import_view.py`, `src/ui/samsara_import_history.py`, `src/ui/performance_exceptions_view.py`, `src/ui/rankings_tab.py`, `src/ui/individual_schedule.py`, `src/ui/master_board.py`, `src/ui/availability_rules_tab.py`, `src/ui/callout_stats_tab.py`, `src/ui/board_dialogs.py`, operator/architecture docs, UI/E2E/failure tests, and `swarm_regression.py` | Service calls behind every button/form/rerun, interactive board & static fallback parity, session-key purge prefixes, optional Quick-Log timing fields, degraded DB -> healthy retry, and S01–S21 browser journey (desktop, `<640 CSS px`, touch, print, `<= 2`-click shortcuts, `<2 min` weekly update) | A5, A8, A9, A10 |
| **44.6** | Final cross-slice integration check | Runs in a fresh read-only chat ONLY after `44.1`–`44.5` all hold **Ship** (with every repair-affected slice rerun on the final frozen SHA) | Cross-slice contracts, zero repair-delta overlap with any retained unaffected verdict, 100% changed-file coverage across `62eecbbdfd94b42c8f013a79476d1bfe5081b996..HEAD`, fresh two-stack Stage 2 without reuse, `_evidence.py check`, `_receipt.py check --scoped`, independent oracles, and consolidated Ship/Block recommendation | A1–A10 |

- **Blindness & independence:** Each reviewer (`44.1`–`44.5`) runs in a separate fresh chat, starts without `docs/HANDOFF.md`, `docs/archive/HANDOFF-*.md`, builder summaries, or other slice verdicts, traces callers outside its slice, and persists its independent **Ship** or **Block** verdict (pinned to the reviewed SHA, outside tracked files) before inspecting any prior records.
- **Blocking & repair reruns:** Any **Block** holds the release. After targeted repairs commit on a new frozen SHA, rerun every slice affected by the repaired files or their callers blindly on the new SHA; do not reuse a prior verdict for any modified or caller-impacted slice.
- **Final check (`44.6`):** Only after all five slices hold **Ship** (with all affected slices cleared at the final frozen SHA), run one final read-only fresh chat verifying that all five parts work together end to end, confirming zero unreviewed files across the full diff and zero unverified overlap with any repair delta, running fresh Stage 2 without reuse on Python and TypeScript stacks, and delivering the final advisory recommendation to the owner.

## Wave Execution & Fresh-Chat Map

| Wave / chat | Tasks | Mode | Model | Exit and reason |
|---|---|---|---|---|
| Wave 1 / Chat 1A | Tasks 1-2 | batched chat | Gemini 4 Neon (Medium) | P1 · independent baselines |
| Wave 1 / Chat 1B | Tasks 3-4 | batched chat | Gemini 4 Neon (Medium) | P2 · shared types and authorization |
| Wave 2 / Chat 2A | Task 5 | sequential chat | Gemini 4 Neon (High) | P1 + diagnostic worktree P2 (held open for Task 6) · persisted schema |
| Wave 2 / Chat 2B | Task 6 | isolated chat | Gemini 4 Neon (High) | Combined Task 5+6 P2, receipts & migration proofs · isolated DDL and restore |
| Wave 3 | Tasks 7-12 | `/swarm` | Gemini 4 Neon (High) | P2 · merged math and parsers |
| Wave 4 / Chat 4A | Tasks 13-15 | batched chat | Gemini 4 Neon (High) | P2 · historical ledger writes |
| Wave 4 / Chat 4B | Tasks 16-18 | batched chat | Gemini 4 Neon (High) | P2 · HELD pending R01–R15 and independent verification |
| Wave 4 / Chat 4C | Task 19 | sequential chat | Gemini 4 Neon (Medium) | P2 · confidential export |
| Wave 5 / Chat 5A | Tasks 20-22 | batched chat | Gemini 4 Neon (High) | P2 · solver input contract |
| Wave 5 / Chat 5B | Tasks 23-24 | batched chat | Gemini 4 Neon (High) | P2 · explicit activation |
| Wave 6 / Chat 6A | Tasks 25-27 | batched chat | Gemini 4 Neon (High) | P2 · batch integrity |
| Wave 6 / Chat 6B | Task 28 | sequential chat | Gemini 4 Neon (Medium) | P1 · schema contract |
| Wave 7 | Tasks 29-34 | `/swarm` | Gemini 4 Neon (High) | P2 · integrated view checks |
| Wave 8 / Chat 8A | Tasks 35-37 | batched chat | Gemini 4 Neon (High) | P2 · cross-view state |
| Wave 8 / Chat 8B | Tasks 38-39 | batched chat | Gemini 4 Neon (High) | P2 · shared UI permissions |
| Wave 8 / Chat 8C | Tasks 40-41 | batched chat | Gemini 4 Neon (High) | P2 · joined workflows |
| Wave 9 / Chat 9A | Tasks 42-43 | batched chat | Gemini 4 Neon (High) | Full · both stacks and real application |
| Wave 9 / Chat 9B | Task 44 | isolated chat | Gemini 4 Carbon (Medium) | Full · 5 blind slice chats (44.1–44.5) + repair reruns + final cross-slice check (44.6), no reuse |
