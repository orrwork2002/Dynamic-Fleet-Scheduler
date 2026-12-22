# Weighted Driver Ranking & Excused Attendance — Milestone Handoff Log

- **Milestone:** Weighted Driver Ranking, Dynamic Reliability Bounds, Streamlined Excused Attendance & Draft Comparison Visual Clarity
- **Target Branch:** `feat/driver-rankings-excused-attendance` *(to be cut from `main` in Wave 1 / Chat 1A)*
- **Prior Milestone Archive:** Interactive Schedule Board Waves 1–6 archived in [HANDOFF-interactive-board-waves-1-3.md](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/docs/archive/HANDOFF-interactive-board-waves-1-3.md) and [HANDOFF-interactive-board-waves-4-6.md](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/docs/archive/HANDOFF-interactive-board-waves-4-6.md).
- **Status:** Planning complete (`docs/ROADMAP.md` validated cleanly on `main`); owner confirmed `D-013a` (maximize vehicle utilization via soft `eff_max_wkly` spillover up to hard `base_max_wkly`), ready for single-`/goal` end-to-end execution starting from Wave 1 / Task 1.
- **Confirmed & Active Policy Decisions (`docs/DECISIONS.md` `D-013`):**
  - `D-013a` *(Confirmed 2026-12-21)*: Hard weekly cap stays `max(base_max_wkly, locked_w)`; Tier 2 `eff_max_wkly` is enforced as a `-180_000` soft cap strictly below coverage (`-10_000_000`) and weekend rest (`-250_000`) so vehicle utilization is always maximized before opening seats.
  - `D-013b`: Strict waterfall for Phase C surplus & Phase D grounding cuts.
  - `D-013c`: Manual override pins rank only; `policy.enabled and config.use_rank_priority_mode` precedence; `policy.enabled=True` with reclassification banner.
  - `D-013d`: Ranking attendance cutoff `include_future_cycle_days=False` through `get_hub_today()`.

---
*(Append ~100–150 word delta per completed chat below, including actual model used, changed files, per-commit `+ins/-del` stats, commit SHA, checks run and counts, and any open follow-ups.)*

### Wave 1 Complete — Branch Setup, Domain/ORM Schema & Alembic Migration `0004` (Tasks 1–2)
- **Models & Routing:** Task 1 (`rank-neon`, `gemini-4-neon-medium`, 23/23 turns), Task 2 (`mig-neon-hi`, `gemini-4-neon-high`, 25/25 turns), read-only verifier (`scope-carbon`, `gemini-4-carbon-medium`), coordinator (`gemini-4-neon-xhigh`) — all verified `ROUTING PASS`.
- **Commits & Stats (`feat/driver-rankings-excused-attendance`, cut from `main` `746107922966`):**
  - `c6e73574c57b` — `style: format legacy models, database, and persistence tests` (`3 files, +333/-97`, AST-identical)
  - `078937f9e3f9` — `feat(schema): add hard_min_wkly, rank solver config, excused parity, and normalized ranking ORM tables` (`3 files, +788/-1`)
  - `76483fd58348` — `style: format legacy migration tests` (`2 files, +1049/-332`, AST-identical)
  - `e7685acaf861` — `feat(migrations): add reversible Alembic 0004 for driver rankings and excused attendance` (`3 files, +1462/-23`)
- **Verification & Gates:** Task 1 Red (`5 failed`) → Green Stage 1 (`15 passed`, 553 → 558); Task 2 Red (`4 failed`) → Python Stage 2 (`546 passed, 15 skipped`, 553 → 561, offline PG SQL + SQLite `0003→0004→0003→0004` backfill/reversibility verified; live PostgreSQL skipped/unverified per trial boundaries); `_evidence.py check` & `_receipt.py check --scoped` PASS.

### Wave 2 Complete — Pure Ranking Engine, Manager-Only Async Ranking Store & Logout Purge (Tasks 3–4)
- **Models & Routing:** Task 3 (`rank-neon`, `gemini-4-neon-medium`, 35/35 cumulative turns), Task 4 (`store-neon-hi`, `gemini-4-neon-high`, 23/23 turns), read-only verifier (`scope-carbon`, `gemini-4-carbon-medium`), coordinator (`gemini-4-neon-xhigh`) — all verified `ROUTING PASS`.
- **Commits & Stats (`feat/driver-rankings-excused-attendance`, after Wave 1 handoff `084294f91b1f`):**
  - `d485a495a96d` — `feat(ranking): implement pure weighted ranking engine, Two-Tier bounds, and safe CSV I/O` (`2 files, +1233/-0`)
  - `3865d4118b8b` — `feat(ranking): add Manager-only async ranking store and logout session purge` (`5 files, +2796/-0`)
- **Verification & Gates:** Task 3 Green Stage 1 (`10 passed`, 553 → 571, zero `streamlit`/DB imports); Task 4 Red (`1 failed` in `tests/test_auth.py`) → Python Stage 2 (`568 passed, 15 skipped`, 553 → 583; live PG skipped/unverified; RBAC allowed/denied across `None`/Unauthenticated/Driver/Manager, roster-reload `delete(DriverProfileORM)` survival, foreign-thread `_bg_loop` DB snapshot evaluation, dual logout purge); `_evidence.py check` & `_receipt.py check --scoped` PASS.
- **Wave 3 Track A Follow-Up Note:** Unwrap `archive_map.get("snapshots")` (per `src/state_persistence.py:511,1017`) and verify real archive snapshots in Task 6 `compute_live_ranking_snapshots_db`.

### Wave 3 Pre-Merge Checkpoint — Verified Track Tips Ready for Sequential Join
- **Wave 3 Base SHA:** `6684f64971980a2ef0e25d6b7392aeabcfdce4d7` (`feat/driver-rankings-excused-attendance`)
- **Cleared Track A Tip (`attendance`, `gemini-4-neon-medium`, `swarm-attendance-2eec797e`):** `4642dc15b45f5477f1d7f1f9b698f4e236e931d5` (1 verifier-directed correction; 7 owned files; frozen-contract diff empty; Task 6 Stage 2 & `_evidence.py check` PASS; 50/50 turns `ROUTING PASS`).
- **Cleared Track B Tip (`solver`, `gemini-4-carbon-medium`, `swarm-solver-f6d38472`):** `24d44a333d17d0899b024e8cdaf5a90fd106eeef` (0 retries; 4 owned files; frozen-contract diff empty; Stage 1 & benchmark PASS; 39/39 turns `ROUTING PASS`).
- **Verified By:** `@verifier` (`gemini-4-neon-xhigh`, 42/42 turns `ROUTING PASS`, board `#36`). Proceeding to sequential merge into `feat/driver-rankings-excused-attendance` and integrated Python Stage 2.

### Wave 3 Complete — Parallel Excused Attendance & CP-SAT Rank Solver Join (Tasks 5–8)
- **Models & Routing (`ROUTING PASS` verified in `#28`, `#36`, `#39`):**
  - Track A (`attendance`, `gemini-4-neon-medium`, 50/50 turns, `workspace: share` `swarm-attendance-2eec797e`): Tasks 5–6
  - Track B (`solver`, `gemini-4-carbon-medium`, 48/48 turns, `workspace: share` `swarm-solver-f6d38472`): Tasks 7–8
  - Shared Verifier (`verifier`, `gemini-4-neon-xhigh`, read-only `workspace: inherit`): verified both tracks, empty frozen-contract diffs, disjoint ownership (`[]` overlap), and routing
  - Coordinator (`gemini-4-neon-xhigh`): checkpointed tips, merged sequentially into `feat/driver-rankings-excused-attendance`, ran integrated Stage 2
- **Parallelism & Retries (Verified Overlap):**
  - Track A active work: `2026-12-21T14:13:59.767-08:00` → `14:31:00.503-08:00` (initial), `14:42:43.284-08:00` (1 verifier-directed correction removing local-collaborator stub in `tests/test_persistence.py`)
  - Track B active work: `2026-12-21T14:15:02.828-08:00` → `14:40:34.800-08:00` (initial), `14:55:17.457-08:00` (1 integrated-Stage-2 correction scoping `_pin_deterministic_cp_sat` before unpinned 5.0s regression solve in `tests/test_solver.py`)
  - **Measured Concurrent Overlap:** `14:15:02.828` to `14:31:00.503` = **15m 57.7s** of active simultaneous work in two distinct native `workspace: share` worktrees from base SHA `6684f64971980a2ef0e25d6b7392aeabcfdce4d7`.
- **Track Tips, Commits & Per-Commit Stats (`+ins/-del`):**
  - Track A Tip `4642dc15b45f`:
    - `6c0701b44a20` — `style: format legacy swap routes and role tests` (`3 files, +1027/-356`, AST-identical)
    - `f4419aeae8b3` — `feat(attendance): add excused call-out categories, 1-click toggle, and Driver redaction` (`3 files, +586/-2`)
    - `8562ef0ddb3c` — `style: format legacy attendance service` (`1 file, +56/-18`, AST-identical)
    - `cb15c4cf8c6e` — `feat(attendance): add excused tardies, daily quick-log, excused metrics, and archive snapshot unwrapping` (`4 files, +907/-11`)
    - `4642dc15b45f` — `test(attendance): exercise real SQLite collaborators in excused rolling metrics test` (`1 file, +102/-79`)
  - Track B Tip `d606f9589318`:
    - `ba40d15b8574` — `style: format legacy mid-cycle freeze and tests` (`2 files, +75/-26`, AST-identical)
    - `fea4f463f33d` — `feat(solver): add rank-prioritized Phases A-D target allocation to mid-cycle freeze` (`2 files, +642/-1`)
    - `3cdcf56298d6` — `style: format legacy solver and tests` (`2 files, +445/-157`, AST-identical)
    - `24d44a333d17` — `feat(solver): integrate hard floors, rank shift priority, and D-013a soft caps into CP-SAT` (`2 files, +1034/-55`)
    - `d606f9589318` — `test(solver): scope deterministic CP-SAT context before unpinned rank-mode regression check` (`1 file, +26/-24`)
  - Coordinator Checkpoint & Sequential Merge Commits: `04dbfee` (tip checkpoint), `142b20cbd1b2` (Track A + Track B initial merges), `21f36cbc06ad` (Track B fix merge — integrated code SHA).
- **Integrated Verification & Gates (`21f36cbc06add29965ac27dd78e6770698e7dbd3`):**
  - Python Stage 2 (`run_checks.py --full-suite --security --format-check` across all 21 changed Python targets): PASS (`585 passed, 15 skipped`, test count `553 → 600`; live PostgreSQL skipped/unverified per trial boundaries).
  - `_evidence.py check` & `_receipt.py check --scoped`: PASS (21 changed source targets, clean working tree). Wave 3 worktrees retired cleanly; paused before Wave 4 (Tasks 9–20) per owner instruction.

### Wave 4 Complete — Persistence, Serialization, Excel Import & `_bg_loop`-Safe Solve Wiring (Task 9)
- **Models & Routing:** Task 9 (`persist-neon`, `gemini-4-neon-medium`, 31/31 turns), read-only verifier (`audit-carbon`, `gemini-4-carbon-medium`, 5/5 turns), coordinator (`gemini-4-neon-xhigh`) — all verified `ROUTING PASS` (`#47`). Time limit explicitly waived by owner prior to Wave 4 resume.
- **Commits & Stats (`feat/driver-rankings-excused-attendance`, after Wave 3 handoff `76d2d20ea44c`):**
  - `eb35a9b48ab5` — `style: format legacy serialization and excel modules` (`4 files, +517/-151`, AST-identical)
  - `b17d625c6b58` — `feat(persistence): propagate hard_min_wkly, rank config, and live DB ranking snapshots across persistence, serialization, stack builds, and Excel import` (`7 files, +921/-9`)
- **Verification & Gates:** Red TDD (`5 failed, 70 passed`) → Python Stage 2 (`run_checks.py --full-suite --security --format-check`, 28 targets: `590 passed, 15 skipped`, test count `553 → 605`; live PG skipped/unverified; thread-isolated `_bg_loop` DB ranking load verified under `_ForbiddenSessionState`); `_evidence.py check` & `_receipt.py check --scoped` PASS (27 changed source targets, clean tree).

### Wave 5 Complete — Live Board Right-Click / Touch Quick-Log Attendance & Dual-Stack Gate (Tasks 10–12)
- **Models & Routing:** Task 10 (`board-ui-hel`, `gemini-helium-high`, 14/14 turns), Tasks 11–12 (`board-py-neon`, `gemini-4-neon-medium`, 41/41 turns), read-only verifier (`audit-carbon`, `gemini-4-carbon-medium`), coordinator (`gemini-4-neon-xhigh`) — all verified `ROUTING PASS` (`#53`).
- **Commits & Stats (`feat/driver-rankings-excused-attendance`, after Wave 4 handoff `9d5035223230`):**
  - `b6708bd945e5` — Task 10 frontend context menu, touch `⋮` trigger, Vitest tests & committed Vite bundle (`9 files, +700/-82`, `package.json`/`package-lock.json` untouched)
  - `3f7896223291` — Task 11 `canQuickLogAttendance` payload gate & `InteractiveBoardAttendanceEvent` parser (`4 files, +407/-4`, zero `streamlit` in `src/board_actions.py`)
  - `3a24434fcebe` — Task 12 Manager-only `attendance_quick_log_dialog` (redacted open-shift emails) & Live Master Board dispatch (`4 files, +897/-2`)
- **Verification & Gates:** Task 11 Red (`4 failed`) → Stage 1 (`33 passed`); Task 12 Red (`5 failed`) → Stage 1 (`34 passed`); Dual-Stack Stage 2 at `3a24434fcebe`: Python (`599 passed, 15 skipped`, 35 targets, test count `553 → 614`), TypeScript (`run_ts_checks.py --full-suite --security --build`: `24 passed, 0 skipped`, 4 targets; `npm run format:check` PASS; `git diff --exit-code src/ui/interactive_board/frontend/build/` PASS; note `--audit` flagged only pre-existing untouched devDependency advisory `parse5`/`jsdom` `GHSA-wp8c-jm64-5g84`); `_evidence.py check` (Python + TS) & `_receipt.py check --scoped` (39 targets) PASS.

### Wave 6 Complete — Manager UI Tabs, Draft Comparison Visual Clarity & Non-Mocked E2E Suite (Tasks 13–19)
- **Models & Routing:** Tasks 13–14 (`ui-rank-hel`, `gemini-helium-high`, 44/44 turns), Tasks 15–16 (`ui-ops-hel`, `gemini-helium-high`, 47/47 turns), Tasks 17–18 (`ui-draft-hel`, `gemini-helium-high`, 29/29 turns), Task 19 (`e2e-neon`, `gemini-4-neon-medium`, 43/43 turns), read-only verifier (`audit-carbon`, `gemini-4-carbon-medium`), coordinator (`gemini-4-neon-xhigh`) — all verified `ROUTING PASS` (`#63`).
- **Commits & Stats (`feat/driver-rankings-excused-attendance`, after Wave 5 handoff `ee3157d2aae6`):**
  - `45af17d75e59` — Task 13 Manager-only `🏆 Driver Rankings & Priority` tab & tests (`2 files, +1910/-0`)
  - `b52ff852f9c1` — `style: format legacy sidebar, components, and UI tests` (`5 files, +846/-245`, AST-identical)
  - `5a82325c9de4` — Task 14 `app.py` Rankings tab routing, Sidebar toggle/revision token & Add Driver `hard_min_wkly` (`6 files, +270/-0`)
  - `e59dc9543f2c` — `style: format legacy attendance, control panel, and availability UI files` (`4 files, +335/-105`, AST-identical)
  - `9eda176a6f47` — Task 15 Attendance Daily Quick-Log, excused KPIs & 1-click Excused toggle (`2 files, +1030/-77`)
  - `800f39ad9c3e` — Task 16 Control Panel & Availability Rules Hard Floor, rank previews & solver snapshots (`4 files, +627/-6`)
  - `bac3aa7d99db` — Task 17 Draft Sandbox Hard Floor, rank previews & A/B solve toggle (`2 files, +493/-0`)
  - `b371ef742a34` — `style: format legacy schedule diff tests` (`1 file, +33/-9`, AST-identical)
  - `1c6b8b35c545` — Task 18 Draft comparison blue Worked vs dashed slate OFF, Removed strikethrough & legend (`2 files, +281/-34`)
  - `9967dc21a78d` — Task 19 non-mocked E2E scenario suite (`tests/test_ranking_e2e_scenarios.py`, 5 scenarios) & `docs/DECISIONS.md` `D-013` notes sync (`2 files, +1325/-1`)
- **Verification & Gates (`9967dc21a78decee6277e3dcb3a714d8d51f1aef`):**
  - Python Stage 2 (`run_checks.py --full-suite --security --format-check`, all 51 branch-changed `.py` files): PASS (`638 passed, 15 skipped`, test count `553 → 653`; live PostgreSQL skipped/unverified).
  - TypeScript Stage 2 (`run_ts_checks.py --full-suite --security --build`, 4 targets): PASS (`24 passed, 0 skipped`; `npm run format:check` PASS; `git diff --exit-code src/ui/interactive_board/frontend/build/` PASS; `--audit` flagged only untouched pre-existing devDependency advisory `parse5`/`jsdom` `GHSA-wp8c-jm64-5g84`).
  - `_evidence.py check` (Python 51 + TS 4) & `_receipt.py check --scoped` (55 targets, clean tree) PASS. Proceeding to Wave 7 / Task 20 blind read-only Carbon Medium adversarial code review.

### Wave 7 — Blind Adversarial Code Review (Pass 1) & Remediation
- **Pass 1 Blind Review (`34bb250f-12d9-479b-82f8-eb5cd5e811d5`, `Gemini Carbon (Medium)`, read-only on `main..c3726ccc1385`):** Returned **`Block`** (0 Blocking, 1 High: `_apply_imported_excel_schedule` omitted `d_orm.hard_min_wkly` on existing rows; 1 Medium: `MANAGER_RANKING_SESSION_KEY_PREFIXES` missed `qlog_*`/`stats_*`/`callout_stats_reclassify_*` widget keys; 1 Low nit on exporter `Hard Floor` symmetry). Fresh dual-stack Stage 2 passed (`638 passed, 15 skipped`; TS `24 passed`; `--audit` noted untouched pre-existing `parse5`/`jsdom` devDependency advisory).
- **Remediation (`remed-neon-hi`, `gemini-4-neon-high`, after `c3726ccc1385`):**
  - `c300694de525` — `fix(import): persist clamped hard_min_wkly during live Excel import` (`2 files, +219/-1`, real async SQLite test for `Min Wkly` lowering & `Hard Floor` persistence)
  - `f046d9438b4a` — `fix(auth): scrub quick-log, excused, and rank-toggle keys on logout` (`2 files, +77/-0`)
- **Fresh Dual-Stack Stage 2 Post-Remediation (`f046d9438b4a`, without `--reuse-stage2`):** Python PASS (`640 passed, 15 skipped`, 51 targets, test count `553 → 655`), TypeScript PASS (`24 passed, 0 skipped`, 4 targets; `npm run format:check` PASS; `git diff --exit-code src/ui/interactive_board/frontend/build/` PASS), `_evidence.py check` & `_receipt.py check --scoped` PASS. Proceeding to fresh blind read-only Carbon Medium delta review on `c3726ccc1385..HEAD`.
- **Pass 2 Blind Delta Review (`45d16102-3ccd-49e5-a130-2146a2fba099`, `Gemini Carbon (Medium)`, read-only on `c3726ccc1385..0805b096a5a9`):** Returned **`Ship`** (0 Blocking, 0 High, 0 Medium, 0 Low findings; both Pass 1 High #1 and Medium #1 confirmed remediated with zero mocked local `src/` collaborators). Fresh dual-stack Stage 2 executed independently without `--reuse-stage2`: Python PASS (`640 passed, 15 skipped`, 51 targets, `553 → 655`), TypeScript PASS (`24 passed, 0 skipped`, 4 targets; `npm run format:check` PASS; `--audit` flagged only untouched pre-existing `parse5`/`jsdom` devDependency advisory `GHSA-wp8c-jm64-5g84`), Vite bundle parity PASS, `_evidence.py check` & `_receipt.py check --scoped` PASS.
- **Ready for Owner Sign-Off (`A1`–`A10`):** Tested code SHA `f046d9438b4a7c34fc740605d34435b650c9145d`; blind-reviewed SHA `0805b096a5a9cdff194e9cc333267d8cd1e1655f`; live PostgreSQL skipped/unverified per trial boundaries; not merged to `main` (`746107922966`). Awaiting owner walkthrough and `Owner sign-off: <date> — A1–A10 pass`.

### Post-Wave-7 Coordinator Audit & Remediation Pass (After `6d6c048fda25`)
- **Atomic Remediation Commits on `feat/driver-rankings-excused-attendance`:**
  - `875b85e` — `fix(solver): enforce D-013a coverage and weekend-rest priority via staged lexicographic CP-SAT` (`2 files, +359/-13`; preserves Legacy OFF parity and honest timeout `FEASIBLE` status)
  - `1480d42` — `chore(frontend): upgrade jsdom devDependency to ^27.0.1 to resolve GHSA-wp8c-jm64-5g84` (`2 files, +254/-155`; resolves `parse5@8.1.1` / `jsdom@27.4.0`, MIT/permissive dev-only)
  - `a748baa` — `fix(auth): scrub residual manager flash, live-edit, SMTP, and editor keys on logout and role downgrade` (`3 files, +125/-27`)
  - `879fa7b` — `fix(attendance): enforce identical latest-(created_at, id) ordering across attendance UI and ranking store` (`4 files, +251/-6`)
  - `19aadcb` — `fix(ranking): escape leading-whitespace CSV formula markers in sanitize_csv_text_cell` (`2 files, +16/-3`)
  - `aa8abdf` — `fix(draft): pass cycle_dates into scaled-target previews for non-Sunday mid-cycle freezes` (`2 files, +146/-0`)
  - `0836589` — `fix(attendance): isolate open-shift email failures from committed call-outs and cache refresh` (`2 files, +154/-27`)
  - `294d495` — `perf(rankings): consolidate tab DB reads, atomic multi-row writes, and per-rerun preview memo` (`8 files, +474/-97`)
- **Open Owner Decisions & Unverified Environments:** Live PostgreSQL (`alembic upgrade head` / revision `0004_driver_rankings_and_excused` runtime round-trip) and outbound TLS SMTP remain pending owner verification; ambiguous `0.5` tardy weight default (`RankingPolicyConfig.tardy_weight=0.5`) preserved unchanged for owner review.

### Post-Review Corrective Return (After `de0e127e06d8`)
- **Commits on `feat/driver-rankings-excused-attendance`:**
  - `65ee2a2` — `fix(rankings): commit Hard Floor and custom stat matrix edits in one transaction` (`3 files, +332/-31`; threads custom ranking value upserts/deletes into `_persist_and_sync_state_async`'s single atomic transaction, updates session/cache strictly post-commit, clears `_ranking_rerun_memo` across all mutation helpers, and adds dual-trigger SQLite rollback + reload regression tests in `tests/test_rankings_tab_ui.py`)
  - `fee1491` — `fix(attendance): read Daily Quick-Log date directly and reject stale repeat overwrites` (`6 files, +993/-181`; adds Manager-only `_db_list_incidents_for_date` decoupled from rolling analytics filters, displays stored classification and disables already-logged Daily Quick-Log buttons while keeping 1-Click Reclassification available for out-of-window dates, adds fail-closed `AttendanceConflictError` guards on `_execute_mark_slot_called_out`, `_db_record_tardiness`, `_execute_update_call_out_excused`, and `_db_update_tardiness_excused`, and adds full coverage in `tests/test_swap_routes.py`, `tests/test_persistence.py`, and `tests/test_availability_and_callout_ui.py`)
- **Next Gate:** Fresh dual-stack Stage 2 verification, unchanged external `D-013a` weekend-rest & `swarm_regression.py` checks, desktop + `<640px` browser walkthrough on the frozen HEAD, and fresh read-only Gemini 4 Carbon (Medium) delta review from `de0e127e06d8..HEAD`.
- **Delta Review (`5c6f8de4-915f-4683-98fc-875cd490e1dd`, `Gemini 4 Carbon (Medium)`, read-only on `de0e127e06d8..7e8773c86b32`):** Returned **`Ship`** (`0` Blocking, `0` High, `2` non-blocking Medium polish notes, `1` Nit); independently verified `swarm_regression.py` (`3/3` PASS), `test_d013a_weekend_rest.py` (`8/8` PASS), Python Stage 2 (`661 passed, 15 skipped`), Frontend Stage 2 (`24 passed, 0 audit vulns`), bundle parity, `_evidence.py check`, and `_receipt.py check --scoped`.

### Owner Local Testing, Migration `0004` Hardening & Pre-Merge Sign-Off
- **Additional Migration `0004` Hardening Commits (After `7e8773c`):**
  - `3c93f98` — `fix(migrations): skip pre-created ranking tables and indexes in online 0004 upgrade` (`2 files, +353/-226`; prevents `DuplicateTableError` when `init_db()` / `Base.metadata.create_all` creates the 4 ranking tables before `alembic upgrade head`, while keeping offline `--sql` output unchanged)
  - `ebcfd05` — `fix(migrations): fail fast if pre-existing ranking table misses 0004 columns` (`2 files, +98/-0`; rejects incompatible legacy prototype ranking tables with a clear `RuntimeError` instead of silently skipping `CREATE TABLE`)
- **Owner Local Neon PostgreSQL & App Verification:** Owner verified `alembic downgrade -1` → `alembic upgrade head` (`0004_driver_rankings_and_excused`) against live Neon PostgreSQL and tested `streamlit run app.py` locally (`tardy_weight = 0.5` kept as default).
- **Owner sign-off:** `2026-12-22 — A1–A10 pass` *(approved for local merge to `main` after fresh Stage 2 verification and scoped Carbon Medium delta review on `7e8773c..HEAD`)*
