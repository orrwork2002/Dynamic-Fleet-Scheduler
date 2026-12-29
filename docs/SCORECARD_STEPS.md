# Scorecard work assignments

**Start with R01.** Keep the existing Goal, board, branch and 28 commits through `b4c996a`. Tasks 1–15 are closed. Tasks 16–18 remain on hold. Finish R01–R15 and the Wave 4B exit check before 19a. Keep the original 1–44 identifiers for cross-references. Each row below is one assignment. The numbered task in [ROADMAP.md](ROADMAP.md) defines the required result and proofs for all its rows.

## Dispatch and acceptance

1. The coordinator posts one row, its exact starting SHA, mandatory model, one observable outcome and a test that would fail without the change. Require a fresh author at each roadmap boundary and after at most three related rows. Use Gemini 4 Neon (High) for 4B repairs. Otherwise honor the enclosing chat or track model. Keep one writer for coupled files. Follow the Wave 7 worktree rules or serialize. Verifiers begin with the rules and derive an independent counterexample before implementation.
2. On a clean tree confirm the branch, model and imports. Run Devkit’s scoped receipt check. Read the applicable decisions, role rules, tests, dependencies and existing helpers. Search affected callers and constructors. Identify the existing function or module that owns the behavior and reuse it. If none fits, explain the missing capability before introducing a new abstraction. Paths in this row are the maximum write scope. Skip an unnecessary edit. If a required caller or helper is missing, stop and ask the coordinator to reassign and revalidate scope. Never copy code to work around a boundary.
3. Keep one concern per task, including its implementation, all affected callers and companion tests. Devkit’s 50–300 lines are a soft planning guide. Never break up a cohesive change, omit tests, pause or require extra approval because of line count. Separate independently shippable behavior even if it fits in a short diff. For each new bug or guard prove the assertion fails as intended via `run_checks.py --expect-red`, then run P1 including affected sources and tests. Use the original task’s full proof set by its last row. A test-only row can add coverage without changing source. P1 must cover each modified source by direct import or companion. The path limit applies to writes only. Include additional existing tests read-only where needed. Keep integration tests with the relevant producer. Use existing fixtures and no new dependencies.
4. Stage named paths only. Run the external check below. A read-only verifier inspects the entire staged change, including tests, new files, duplicate behavior, silent skips, write scope, regression risk and how data volume scales. State which single outcome the diff delivers and which existing implementation it reuses or why a new one is necessary. Flag unrelated behavior and duplicated logic regardless of size. Post the findings and diff fingerprint for the coordinator to accept. Only then commit a single concern, check the committed diff again and compare fingerprints. No self-approval, partial staging, splitting by line number or moving implementation into tests. If the diff changes, repeat review. A genuinely complete no-change row needs independent proof on the current SHA instead of an empty commit.
5. After each accepted commit run scoped receipts. Record row, SHA, counts, files, actual model, risks and proof on the board before issuing another row. On handoff run the original gates, including fresh P2 for high-risk work. The coordinator alone updates and separately commits the handoff. Do not overwrite the pause record. Only the user may resume a paused run. Task 43 ends at the frozen candidate or a supported blocker. Task 44 stays outside the Goal.

### Scope check

Use the recovery folder given by the coordinator as `$recovery`, even from a worker worktree. The script reads the committed table at the assigned base. Run from the worktree root with the verified Python 3.12 interpreter. For each command check the exit immediately. Supply the actual row and the full assigned base SHA.

```powershell
& $py -B "$recovery/check_step.py" $step $baseSha
# Only after approval and the one commit
& $py -B "$recovery/check_step.py" $step $baseSha --committed
```

This local check is an extra review step. It installs no hook. Line counts are informational. Exit 0 covers mechanical checks only. Nonzero exits block. The independent verifier evaluates cohesion and reuse in every diff. Keep all Devkit, database, privacy and verification gates. Use the check for changes by authors. Coordinator handoffs, the roadmap amendment and the final freeze follow their own documented gates.

## Repair sequence

R01–R03 protect exception identity. R04–R05 consolidate duplicated helpers. R06–R09 establish and share schedule facts. R10–R12 make malformed data visible. R13–R15 bound reads. Every three rows at most, use a fresh owner and a high-risk P2 handoff. Use the groups R01–03, R04–05, R06–07, R08–09, R10–12 and R13–15. No full rewrite of large modules, historical changes to approved migrations, or change to policy calculations.

The held three commits already implement the original features. R01 uses `R01-test.patch` first. Confirm exactly the new test fails on its eligibility assertion. Inspect the one-line `R01-fix.patch` independently and apply only if it still fits. Keep the fix limited to an omitted logical key when a linked record ID is supplied. R02 separately checks explicitly inconsistent pairs. Never infer approval for a data backfill.

For the shared loader, retain the existing session, check manager authority before SQL, and avoid imports from ranking, scorecards or UI. Project into each consumer’s existing types. Compare the same unadjusted facts on both sides and test each policy against its own expected outputs. Keep original legacy display keys and scorecard driver details. Pass authority through the private ranking chain and check the direct caller in `tests/test_persistence.py`. Never make a fake manager to bypass the check.

For diagnostics use structured event type, source table and a safe identifier only. Never include raw field values, notes or personal details. Exercise all nine audit sites. A malformed string outside a SQL range will never reach Python, so seed in-range bad dates as well. Skip requests only when cancellation history is irrelevant. Preserve requests used by a driver’s detailed view, coaching attachments and saved projections.

### Wave 4B exit

Require independent evidence for audit #58 on the final repair tip. Inspect both consumers, all four copied helpers, all nine parse paths, re-link and recovery after deletion, natural-key reclassification, current-window boundaries, real background execution and server denials. Inspect row volume and the actual queries. Compare the unchanged legacy suite, the 104-shift fixture and manager privacy tests. Run P2 using every changed Python file since `62eecbbdfd94b42c8f013a79476d1bfe5081b996`, verify Stage 2 evidence and scoped receipts, explain all skips, and record the acceptance SHA. A remaining defect or missing mandatory proof holds 4B. Proceed further only within the user’s explicit resume scope.

## 4B · Exceptions and audit repairs

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| R01 | Move one exception between shifts | `src/performance_store.py`, `tests/test_performance_exceptions.py` | Start with the supplied failing same-day case. Change A to B by ID alone, reopen on another connection and check B’s key, the single exclusion and A’s remaining drive time. Preserve audit and version checks. |
| R02 | Protect explicit shift links | `src/performance_store.py`, `tests/test_performance_exceptions.py` | Check creation and editing with a conflicting ID and natural key. Reject contradictory identities atomically. Exercise stale version, different driver, missing parent and rollback. Preserve key-only survival after shift deletion. |
| R03 | Prove natural-key reclassification | `src/performance_service.py`, `tests/test_performance_exceptions.py` | Exercise both incident types without a record ID on a second session. Prove one owning record, expected-old-state conflict and no duplicate exception. Only edit the service on a reproduced failure. |

## 4B · Shared helpers

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| R04 | Give audit attribution one owner | `src/auth.py`, `src/ranking_store.py`, `src/performance_store.py`, `tests/test_auth.py`, `tests/test_ranking_store.py`, `tests/test_performance_exceptions.py` | Share the existing manager actor conversion with both stores after authorization. Preserve trimming, fallback, length and actor history. No login behavior changes. |
| R05 | Give UTC conversion one owner | `src/attendance_time.py`, `src/attendance_service.py`, `src/swap_routes.py`, `src/performance_store.py`, `tests/test_persistence.py`, `tests/test_performance_exceptions.py` | Move the identical pair into a focused time module and switch all three consumers together. Preserve aware offsets, naive DB reads, rejected naive inputs and nulls. Import the new helper from a direct test. Run both Task 14 and 15 suites, including the existing swap route tests. |

## 4B · Schedule and attendance

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| R06 | Characterize the two DB readers | `tests/test_schedule_ledger_store.py` | Against one synthetic DB, pin independent expected counts for active, primary, stacked, archived and historical slots. Cover archive overlap, JSON-only history, mixed names, synthetic open cells and two shifts in one day. Compare unadjusted shared facts. |
| R07 | Unify schedule decoding | `src/schedule_ledger_store.py`, `src/ranking_store.py`, `src/performance_store.py`, `tests/test_schedule_ledger_store.py`, `tests/test_ranking_store.py`, `tests/test_performance_service.py` | Share JSON decoding, grid and serialized block parsing below both stores. Keep vehicle and shift detail for grid-only call-outs. Diagnose invalid week starts without payloads. Verify no reverse imports. |
| R08 | Share slot selection in one session | `src/schedule_ledger_store.py`, `src/ranking_store.py`, `src/performance_store.py`, `tests/test_schedule_ledger_store.py`, `tests/test_ranking_store.py`, `tests/test_persistence.py` | Load assignments, metadata 1/3/4 and historical fallback once per read. Pass real manager context through every caller, including the persistence test. Also run the existing performance service suite. Preserve boundaries, first-seen labels and archive precedence. Avoid historical stats reads. Warn on invalid assignment dates. |
| R09 | Resolve attendance events once | `src/schedule_ledger_store.py`, `src/ranking_store.py`, `src/performance_store.py`, `tests/test_schedule_ledger_store.py`, `tests/test_ranking_store.py`, `tests/test_performance_service.py` | Reuse one loader for both ledgers. Pin latest (created_at, id), excused overrides, vacated shifts, inclusive endpoints and just-outside rows. Warn on malformed call-out and tardiness dates. Keep policy-specific calculations in consumers. |

## 4B · Data diagnostics

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| R10 | Expose skipped incidents | `src/schedule_ledger_store.py`, `src/performance_store.py`, `tests/test_performance_service.py` | Reuse the same date decoder in both unified incident paths. Exercise an invalid in-range date such as 2026-12-1X beside valid rows. Assert a safe diagnostic, retained good results and no leaked personal fields. |
| R11 | Report malformed summary state | `src/performance_store.py`, `tests/test_performance_service.py` | Reject or visibly flag an invalid persisted hub validation result without inventing verified data. Assert a safe diagnostic and unchanged valid summaries. |
| R12 | Make timestamp fallback visible | `src/performance_store.py`, `tests/test_performance_reviews.py` | Detect malformed frozen review times and verify the documented fallback without changing the saved row. Prove immutable history after later edits. |

## 4B · Read volume

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| R13 | Remove irrelevant request reads | `src/performance_store.py`, `src/performance_service.py`, `tests/test_performance_service.py` | Skip swap history for overview, trend and ranking only after proving identical outputs. Trace SQL for 2 and 20 drivers, including a real worker thread. Keep cancellation history for views that show it. |
| R14 | Limit requests for one scorecard | `src/performance_store.py`, `src/performance_service.py`, `tests/test_performance_service.py` | Filter relevant requests before materialization. Preserve week offsets, overlapping PTO, legacy fallback, giveaway direction and shift edges. Warn safely on malformed relevant week data. Test unrelated rows and actual reads. |
| R15 | Load only the selected employee’s reviews | `src/performance_store.py`, `src/performance_service.py`, `tests/test_performance_reviews.py`, `tests/test_performance_service.py` | Constrain coaching and review queries by canonical driver before materialization. Keep all required history for that employee. Prove unrelated rows are never fetched, denied reads fail before SQL and attached reviews remain atomic. |

## 4C · Employee print

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| 19a | Construct the employee projection | `src/performance_service.py`, `src/scorecard_export.py`, `tests/test_scorecard_export.py` | Require a manager before loading one employee. Build only permitted fields. Check missing context, free-text references to others and private canaries before rendering. |
| 19b | Render safe print bytes | `src/scorecard_export.py`, `src/performance_service.py`, `tests/test_scorecard_export.py` | Render the same escaped self-contained HTML for preview and download. Scan content and attributes for secrets, links, scripts and other names. |

## 5A · Evaluation and solver inputs

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| 20a | Round-trip stored policy | `src/ranking_store.py`, `src/ranking_engine.py`, `tests/test_ranking_store.py`, `tests/test_ranking_engine.py` | Propagate every D-014 field through defaults, validation, ORM conversions and required callers. Prove customized and empty legacy databases keep prior values. Block direct activation. |
| 20b | Retain policy through UI edits | `src/ui/rankings_tab.py`, `src/ranking_store.py`, `tests/test_rankings_tab_ui.py`, `tests/test_ranking_store.py` | Grep all UI constructors and acknowledgement paths. Edit an unrelated setting, reload and assert all nondefaults survive. No write during preview. |
| 21a | Evaluate eligible inputs | `src/ranking_engine.py`, `tests/test_ranking_engine.py`, `tests/test_scorecard_ranking.py` | Select within-tier metrics by policy and report included and omitted reasons. Prove 86.25, neutral 50, sample edges, cap, missing denominators and zero spread. No user activation. |
| 21b | Protect ordering and legacy mode | `src/ranking_engine.py`, `tests/test_ranking_engine.py`, `tests/test_scorecard_ranking.py` | Pin existing tier, tie, pin, median and solver contracts with reversed scores and inactive outliers. Exclude availability and departure effects. Preserve off outputs. |
| 22a | Route both evaluation paths | `src/ranking_store.py`, `src/performance_store.py`, `tests/test_ranking_store.py`, `tests/test_scorecard_solve_inputs.py` | Use one existing same-session adapter in live and bundle loaders together. Prove identical inputs, dates, empty/custom settings and off parity. No UI state or seeding. |
| 22b | Verify reads under failure | `tests/test_scorecard_solve_inputs.py`, `tests/test_ranking_store.py` | Exercise an actual background thread, missing auth and DB failure. Check no stale fallback, writes, or per-driver queries with archived history. |

## 5B · Consent and history

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| 23a | Compute a comparison | `src/ranking_store.py`, `src/scorecard_comparison.py`, `tests/test_scorecard_activation.py` | Compute both modes over one read-only cut. Attribute differences to exact inputs. Prove no writes and repeat with a different roster. |
| 23b | Invalidate obsolete consent | `src/ranking_store.py`, `src/scorecard_comparison.py`, `tests/test_scorecard_activation.py` | Bind approval to manager and current reviewed state. Test policy, roster, row and exception changes plus direct writes. Keep activation inaccessible until 24 completes. |
| 24a | Persist immutable history | `src/ranking_history_store.py`, `src/ranking_store.py`, `tests/test_ranking_snapshot_history.py` | Introduce one session-bound snapshot writer with the first protected config path. Reject overwrite. A failing last write must roll back, verified on a fresh connection. |
| 24b | Cover remaining mutation paths | `src/ranking_store.py`, `src/ranking_history_store.py`, `tests/test_ranking_snapshot_history.py`, `tests/test_rankings_tab_ui.py` | Use the same writer for metrics, bulk edits and overrides. Exactly one snapshot per effective operation. Test no-op and rollback for each path. |
| 24c | Allow reviewed switching | `src/ranking_store.py`, `src/scorecard_comparison.py`, `src/ranking_history_store.py`, `tests/test_ranking_snapshot_history.py`, `tests/test_scorecard_activation.py` | Recompute under lock, change mode and append history atomically. Verify current comparison against isolated activation and return to legacy. Leave defaults unchanged. |

## 6A · Import and reversal

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| 25a | Resolve a read-only proposal | `src/samsara_preview.py`, `src/samsara_import_store.py`, `tests/test_samsara_preview.py` | Reuse the parser and matching rules. Test all three and shift-only files, ambiguous and archived drivers, renamed inputs, no roster, mapping, snapshot or seed writes. |
| 25b | Reconcile the proposed rows | `src/samsara_preview.py`, `src/samsara_import_store.py`, `tests/test_samsara_preview.py` | Overlay accepted rows. Classify each tier including mixed errors, thresholds ±1/2/3 min and ±0.01/0.02/0.03 points. Check bridge invalidation and CSV 2 precedence. |
| 25c | Bind the preview | `src/samsara_preview.py`, `src/scorecard_comparison.py`, `tests/test_samsara_preview.py` | Calculate before/after ranking changes on the proposal. Bind actor, decisions and all inputs listed in D-014h. A later edit invalidates earlier consent. |
| 26a | Recheck authority and consent | `src/samsara_import_service.py`, `src/samsara_preview.py`, `tests/test_samsara_commit.py` | Guard the transaction entry under D-008. Prove red, stale and missing yellow consent cannot write. No public commit route until 26d. |
| 26b | Write identity and batch rows | `src/samsara_import_store.py`, `src/samsara_import_service.py`, `tests/test_samsara_commit.py` | Stage sanitized batch and identity changes inside the caller transaction. Check duplicate digest, archive choice, first-write failure and zero active enrollment. |
| 26c | Apply shift changes | `src/samsara_import_store.py`, `src/samsara_import_service.py`, `tests/test_samsara_commit.py` | Persist exact new/changed rows, before-images and summary provenance without committing. Fail in the middle and reopen. Preserve unchanged overlap and manual links. |
| 26d | Complete the atomic import | `src/samsara_import_service.py`, `src/samsara_import_store.py`, `src/ranking_history_store.py`, `tests/test_samsara_commit.py` | Record acknowledgement and ranking snapshot once before exposing commit. Fail the last write. Prove new-session visibility, retries, cache invalidation only on success and safe green commits. |
| 26e | Race two independent sessions | `tests/test_samsara_commit.py`, `tests/test_neon_integration.py` | Race two submits and a concurrent input change on verified disposable PostgreSQL. Prove a single durable winner and correct stale handling. Record actual execution. |
| 27a | Determine reversal safety | `src/samsara_reversal.py`, `src/samsara_import_store.py`, `tests/test_samsara_rollback.py` | Validate current versions against batch after-images. Reject undo A after conflicting B and report safe order. No partial changes. |
| 27b | Reverse only owned changes | `src/samsara_reversal.py`, `src/samsara_import_store.py`, `src/ranking_history_store.py`, `tests/test_samsara_rollback.py` | Restore prior rows or remove owned inserts in one transaction. Preserve logical links, manual edits, mappings and frozen history. Test B then A, injected failure, retry, ranking recovery, invalidation and unchanged schedules. |

## 6B · Export prompt

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| 28a | Publish the exact export prompt | `docs/SAMSARA_AI_EXPORT_PROMPT.md`, `tests/test_samsara_export_contract.py` | Verify the kit checksum. Install the supplied text unchanged and test its three headers, omitted optional data and actual reporting period against the parser. |

## 7 · Track A · Overview and scorecard

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| 29a | Compare the roster | `src/ui/performance_overview_view.py`, `tests/test_performance_overview_view.py` | Render authorized filtered rows, search, sort, presets and correct driver selection. Test AM/PM and inactive history. |
| 29b | Explain the period | `src/ui/performance_overview_view.py`, `tests/test_performance_overview_view.py` | Show coverage, deltas and trends. Verify absent prior data, stale windows, pooled source and long durations. |
| 30a | Present the driver scorecard | `src/ui/driver_scorecard_view.py`, `tests/test_driver_scorecard_view.py` | Show verified attendance, cancellation, productivity, duty, delay and safety with denominators. Test identity change, range change and missing metrics. |
| 30b | Target the right shift | `src/ui/driver_scorecard_view.py`, `tests/test_driver_scorecard_view.py` | Render explained shift history and Add Reason on the selected shift only. Switch date or identity mid-action and prove no stale target. |
| 31a | Save coaching and reviews | `src/ui/driver_scorecard_view.py`, `src/ui/scorecard_coaching.py`, `tests/test_driver_scorecard_view.py` | Wire dated private coaching, optional attached review, standalone freeze and historical reload. Test follow-up, second-write failure and selection change. |
| 31b | Preview and download | `src/ui/driver_scorecard_view.py`, `src/ui/scorecard_coaching.py`, `tests/test_driver_scorecard_view.py` | Use Task 19 bytes. Check printable positive fields, canaries, DB failure and disabled actions. Keep private state out of output. |

## 7 · Track B · Imports and exceptions

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| 32a | Accept uploads | `src/ui/samsara_import_view.py`, `tests/test_samsara_import_view.py` | Render one dropzone and the single prompt source. Exercise shuffled files and changed input. Clear stale decisions, never persist raw uploads. |
| 32b | Resolve identity | `src/ui/samsara_import_view.py`, `tests/test_samsara_import_view.py` | Wire explicit Map, Archived and Skip. Prove ambiguous reassignment, D18 archive, no active profile creation and no forced duty action. |
| 33a | Show impact before consent | `src/ui/samsara_import_view.py`, `tests/test_samsara_import_view.py` | Render exact severity, expected, computed and delta, ranking movement and corrective steps. Validate mixed issues. |
| 33b | Submit once | `src/ui/samsara_import_view.py`, `tests/test_samsara_import_view.py` | Reset consent on change. Test stale confirmation, green-only, red refusal, deliberate submission, double click and snapshot failure through real services. |
| 33c | Show history and undo | `src/ui/samsara_import_view.py`, `src/ui/samsara_import_history.py`, `tests/test_samsara_import_view.py` | Read durable status after reload. Block conflicting undo and exercise successful reversal with later manual data retained. |
| 34a | List and classify incidents | `src/ui/performance_exceptions_view.py`, `tests/test_performance_exceptions_view.py` | Render attendance and operational entries once with provenance and audit. Test visibility outside the rolling filter. |
| 34b | Save one classification | `src/ui/performance_exceptions_view.py`, `tests/test_performance_exceptions_view.py` | Verify category defaults, all five exclusions, exact shift, stale manager race, reclassification and soft delete. No duplicate attendance event. |

## 8A · Controls and navigation

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| 35a | Expose preserved configuration | `src/ui/rankings_tab.py`, `tests/test_rankings_tab_ui.py` | Add numerical controls without losing legacy tiers, overrides, floors and metrics. Exercise an unrelated save and reset cases. |
| 35b | Review and switch modes | `src/ui/rankings_tab.py`, `tests/test_rankings_tab_ui.py` | Show comparison, consent, history and deactivation. Check manager change, new import, failed mutations and cache invalidation on success only. |
| 36a | Route manager views | `app.py`, `src/ui/performance_tab.py`, `tests/test_performance_tab.py`, `tests/test_ui_auth_gate.py` | Wire tab nine and all five destinations using existing services. Preserve driver mode, consume the target before creating widgets and prove visible selection. |
| 36b | Recover safely on rerun | `app.py`, `src/ui/performance_tab.py`, `tests/test_performance_tab.py`, `tests/test_ui_auth_gate.py` | Exercise role downgrade, stale link, degraded reads and healthy retry. Verify exact 9/3 tabs and no private retained state. |
| 37p | Isolate formatter debt | `src/ui/individual_schedule.py` | Only if the preflight still fails. Verify unchanged Python AST and syntax compatibility, run P1 with the existing relevant companion tests and commit mechanical changes alone. |
| 37a | Navigate from Individual and Hub | `src/ui/individual_schedule.py`, `src/ui/performance_tab.py`, `tests/test_scorecard_navigation.py` | Pass manager target only. Assert selected content after a different prior selection and verify absence for PIN drivers. |
| 37b | Navigate from Master and Availability | `src/ui/master_board.py`, `src/ui/availability_rules_tab.py`, `src/ui/performance_tab.py`, `tests/test_scorecard_navigation.py` | Exercise the two remaining origins, static fallback, read-only and drag behavior. Measure two visible clicks from all four origins. |

## 8B · Attendance and privacy

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| 38a | Connect attendance workflows | `src/ui/callout_stats_tab.py`, `src/ui/performance_tab.py`, `tests/test_availability_and_callout_ui.py` | Preserve Call-Out & Reliability Stats. Test reciprocal navigation, optional notice, start, arrival and minutes with missing and zero values. |
| 38b | Keep quick entry safe | `src/ui/board_dialogs.py`, `src/ui/callout_stats_tab.py`, `tests/test_board_dialogs.py`, `tests/test_availability_and_callout_ui.py` | Verify optional fields in the other quick flow. Exercise staged, Draft and Past rejection, vacate and retain, races, reclassification and redacted broadcast. |
| 39a | Exercise server role boundaries | `tests/test_performance_rbac.py`, `tests/test_role_enforcement.py` | Run positive and negative matrix against direct calls with absent, revoked and downgraded contexts. Confirm zero unauthorized mutations. |
| 39b | Inspect serialized data | `tests/test_ui_auth_gate.py`, `tests/test_scorecard_privacy.py` | Search retained sessions, downloads, calendar, XLSX, portal, mail and alternate views for canaries after both exit paths. Use synthetic data only. |

## 8C · Integrated checks

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| 40a | Trace all six solves | `tests/test_scorecard_solver_paths.py`, `tests/test_ranking_e2e_scenarios.py` | Use actual trigger paths and compare off-mode snapshots and published assignments. Include enabled parity, shortage and pins. |
| 40b | Challenge solver invariants | `tests/test_scorecard_solver_paths.py`, `tests/test_mid_cycle_freeze.py`, `tests/test_solver.py` | Exercise both strict settings, weekend rest, crew, six-day, freeze, fill-in and failure/no-write cases with the original independent oracle. |
| 41a | Replay the manager journey | `tests/test_scorecards_e2e.py` | Use real synthetic CSV, SQLite, Streamlit and solver through preview, review, print, activation in isolation, draft and undo. Trace S01–S21. |
| 41b | Replay interrupted writes | `tests/test_scorecards_failures.py`, `tests/test_scorecards_e2e.py` | Use a second manager and reopen after every failure and successful control. Verify consent invalidation, idempotency, rollback and no external calls. |

## 9A · Documentation and freeze

| Step | One outcome | Permitted paths | Proof required |
|---|---|---|---|
| 42a | Document manager steps | `README.md`, `docs/SCORECARD_MANAGER_GUIDE.md` | Walk the exact workflow including alert tiers, duration and denominator examples, recovery, reversal and mode switching. Verify links on synthetic data. |
| 42b | Document architecture and recovery | `README.md`, `docs/SCORECARD_ARCHITECTURE.md`, `docs/DECISIONS.md`, `docs/INVARIANTS.md` | Verify formulas, privacy, migration revision and recovery instructions. Preserve approved decisions, append only supported updates and check links. |
| 43a | Freeze and verify | `docs/HANDOFF.md` | Coordinator alone makes the final handoff commit. Freeze SHA and tree, run the complete Task 43 gates, keep evidence outside the repo and stop. Task 44 requires a separately initiated review. |

**Stop after 43a.** Freeze before the final reruns. Keep A10 open and do not dispatch the independent reviewer.
