# Driver performance scorecards · Milestone handoff

**Planned only.** No scorecard feature, migration, app check, review verdict, activation or owner acceptance has been completed by this document. Branch `feat/driver-performance-scorecards` uses base `62eecbbdfd94b42c8f013a79476d1bfe5081b996`. Previous [roadmap](archive/ROADMAP-driver-rankings-9f24a9c.md) and [handoff](archive/HANDOFF-driver-rankings-9f24a9c.md) retain prior results only.

**Next authorized implementation step** is [Wave 1 / Chat 1A](ROADMAP.md#chat-1a-legacy-observations-and-fixed-examples) after planning approval, a clean tree and the scoped receipt check. The supplied fixture is in the planning kit under `tests/fixtures/scorecards/`. Stage it only in Task 2. Task 28 installs the reference export prompt. If the kit moved, use the same relative paths in the extracted copy. Validate checksums before use.

**Carry forward.** D-014a–i plus the owner’s three-tier preview rules govern. No unresolved product interview. Record any implementation-only refinement with its test. Real isolated PostgreSQL, exact-build desktop/mobile and print, both verification stacks and an independent read-only review remain required. Do not deploy, use actual drivers, enable the default or merge.

## Execution log

Append only observed results per chat or joined wave. Give base/tip, actual routing, affected paths, per-commit stats, contract changes, evidence and unverified items, then next task. Keep final review independent and record sign-off only if given.

### Setup & Wave 1 / Chat 1A — Milestones Docs, Legacy Characterization & 104-Shift Fixture (Tasks 1–2)
- **Branch / Range:** `feat/driver-performance-scorecards` from base `62eecbbdfd94b42c8f013a79476d1bfe5081b996` -> setup `bcbcdb3edcef4e222aa794d225be0892efe1ec19` -> Wave 1A tip `7f8264f11164d80bbb5e525ce3053e798ab2b8cc`.
- **Actual Routing:** Coordinator `gemini-4-neon-xhigh`, Read-only preflight/verifier `preflight` (`gemini-4-neon-high`), Wave 1A author `w1a` (`gemini-4-neon-medium`, matches prescribed Chat 1A model), `monitor` (`gemini-4-neon-xhigh`). Python 3.12.10 (`.venv\Scripts\python.exe`); Node v22.24.0 installed via `fnm` for CI parity.
- **Commits & Stats:**
  - `bcbcdb3` — setup commit: archived prior roadmap/handoff unchanged (exact Git blob parity `79b3163c`/`85831a1f`), installed kit roadmap/handoff with Wave 2 Gate Correction, appended `D-014` decisions/invariants once, preserved `docs/PERFORMANCE_SCORECARDS_HANDOFF.md` (`5cd38629`) and kit `SHA256SUMS.txt` (10/10 intact) (`6 files, +1293/-408`).
  - `0a8aedc` — Task 1 legacy `9f24a9c` golden characterization & regression baselines (`tests/test_ranking_engine.py`, `tests/test_ranking_store.py`, `tests/test_ranking_e2e_scenarios.py`; `3 files, +494/-0`).
  - `7f8264f` — Task 2 immutable kit fixture installation & zero-`src`-import stdlib oracle (`tests/fixtures/scorecards/{drivers.csv,expected.json,hub.csv,shifts.csv}`, `tests/test_scorecard_fixture.py`; `5 files, +579/-0`).
- **Contract Changes:** None (test & fixture baselines only).
- **Evidence:** `validate_roadmap.py --strict-done docs/ROADMAP.md` PASS (18 chat boundaries, 44 tasks); Task 1 perturbation `--expect-red` proved oracle detection (1 failed / 18 passed); Task 1 P1 PASS (42 passed, 0 skipped); Task 2 P1 PASS (3 passed, 0 skipped, 4 falsifications verified); independent verifier `@preflight` confirmed setup, derived independent canonical oracle (`#9`), and ran `pytest` (45 passed, 0 failed) + `ruff check` + `ruff format --check` PASS; `_receipt.py check --scoped` PASS.
- **Unverified / Carry Forward:** Live Neon PG `0004->0005` migration & full P2 pending later waves (direct non-pooler `LOCAL_DEV_DATABASE_URL` reachability confirmed read-only as PG 18.7).
- **Next Task:** Wave 1 / Chat 1B (Tasks 3–4: `src/performance_models.py` contracts & `src/auth.py`/`src/schedule_manager.py` fail-closed explicit manager auth + logout/demotion scrub).

### Wave 1 / Chat 1B — Frozen Typed Contracts & Fail-Closed Explicit Manager Auth (Tasks 3–4)
- **Branch / Range:** `ac28695f78734e7a88c2a4de5385c4c307378da2` -> `bd4fe7a48df7831c7cf43635b4723f4dd62e84da`.
- **Actual Routing:** Author `w1b` (`gemini-4-neon-medium`, matches prescribed Chat 1B model), independent read-only verifier `preflight` (`gemini-4-neon-high`), coordinator `gemini-4-neon-xhigh`.
- **Commits & Stats:**
  - `2ea1a16` — Task 3 frozen cross-track contracts (`src/performance_models.py`, `tests/test_performance_models.py`; `2 files, +4049/-0`).
  - `bd4fe7a` — Task 4 fail-closed `require_explicit_manager` & performance session purge on both exit paths (`src/auth.py`, `src/schedule_manager.py`, `tests/test_auth.py`, `tests/test_ui_auth_gate.py`; `4 files, +251/-2`).
- **Contract Changes:**
  - Created `src/performance_models.py` (53 frozen dataclasses/StrEnums, zero `streamlit`/`sqlalchemy`/`alembic`/`src` imports) freezing identity, policy/window, shift/quality, CSV summary, 3-tier preview, exception/audit/attendance/cancellation, coaching/review/ranking snapshots, metrics/projections, and strict allowlist `EmployeePrintScorecardDTO`.
  - Added `require_explicit_manager()` (rejects `None` before ambient Streamlit session lookup) and `MANAGER_PERFORMANCE_SESSION_KEYS` / `MANAGER_PERFORMANCE_SESSION_KEY_PREFIXES` / `purge_manager_performance_session_keys()` wired into both `src/auth.py:logout_manager()` and `src/schedule_manager.py:_clear_manager_only_session_state()`.
- **Evidence:** Task 3 P1 PASS (10 passed); Task 4 Red `--expect-red` PASS (3 failed / 97 passed) -> P1 PASS (100 passed); Chat 1B P2 (`run_checks.py --full-suite --security --format-check` across 10 changed `.py` files) PASS (`695 passed, 15 skipped`, total `691 -> 710`); `_evidence.py check` PASS; `_receipt.py check --scoped` PASS (`11 branch change(s) verified`); independent verifier `@preflight` confirmed PASS (`110 passed, 0 failed`, `ruff` + `mypy` clean on `src/`).
- **Unverified / Carry Forward:** 15 opt-in live Neon PG tests skipped (`RUN_NEON_INTEGRATION_TESTS=0`; scheduled for Task 6 & final gate).
- **Next Task:** Wave 2 / Chat 2A (Task 5: ORM schema expansion in `src/database.py` with P1 + independent inspection + diagnostic disposable-worktree P2; held open until Task 6 supplies Alembic `0005`).

### Wave 2 / Chat 2A — ORM Expansion (Task 5 — HELD OPEN PENDING TASK 6)
- **Branch / Range:** `7fa02daa274f0f8f5ae823a865ed0e0b6b1c3db2` -> `0da7c690f4186457ce9f065b27b61c0037d4d19f`.
- **Actual Routing:** Author `w2a` (`gemini-4-neon-high`, matches prescribed Chat 2A model), independent read-only verifier `preflight` (`gemini-4-neon-high`), coordinator `gemini-4-neon-xhigh`.
- **Commits & Stats:**
  - `0da7c69` — Task 5 ORM expansion: 12 new performance/scorecard tables + additive columns/checks on `ranking_policy_configs`, `call_out_records`, `tardiness_records`, zero FKs to `driver_profiles`, zero cascading deletes into human/audit data (`src/database.py`, `tests/test_performance_schema.py`, `tests/test_persistence.py`; `3 files, +2841/-1`).
- **Evidence & Wave 2 Gate Correction Proof:**
  - Task 5 P1 PASS (`29 passed, 0 skipped`, total `691 -> 719`, `ruff` + `mypy` + `format` PASS); `_receipt.py check --scoped` PASS (`14 branch changes verified`).
  - Independent verifier `@preflight` audited `Base.metadata` (36 tables, 0 unnamed constraints/indexes, 0 identifiers > 63 chars, 0 FKs to `driver_profiles`, 0 DDL errors on PG & SQLite) and ran diagnostic P2 in disposable detached worktree `%TEMP%\dfs-w2a-diag-p2` at `0da7c69` (main receipts/evidence untouched & hash-verified): **703 passed, 15 skipped, 1 failed** — proven sole failure is `tests/test_migrations.py:1600::test_alembic_0004_upgrade_downgrade_upgrade_backfill_survival_and_metadata_parity_sqlite` due exclusively to pending Alembic `0005`.
- **Status:** **Task 5 HELD OPEN** per Wave 2 Gate Correction; only isolated Task 6 migration owner is cleared to proceed. Combined Task 5 + Task 6 P2, receipts, and all migration proofs (SQLite + offline PG SQL + live isolated PG `RUN_NEON_INTEGRATION_TESTS=1`) are required before closing Wave 2 or starting Wave 3.
- **Next Task:** Wave 2 / Chat 2B (Task 6 `[isolated]`: `alembic/versions/0005_driver_performance_scorecards.py`, `tests/test_migrations.py`, `tests/test_neon_integration.py`).

### Wave 2 / Chat 2B — Alembic `0005_driver_scorecards` & Combined Wave 2 Closure (Tasks 5–6 CLOSED)
- **Branch / Range:** `931f62534e91d8296676c7e125ab5c2dd66289e7` -> `11d69072b367ff63beebe8a3a09a9e5a9dc8bd73`.
- **Actual Routing:** Isolated migration author `w2b` (`gemini-4-neon-high`, matches prescribed Chat 2B model), independent read-only verifier `preflight` (`gemini-4-neon-high`), coordinator `gemini-4-neon-xhigh`.
- **Commits & Stats:**
  - `4900325` — Task 6 reversible Alembic `0005` (`revision="0005_driver_scorecards"`, `down_revision="0004_driver_rankings_and_excused"`), historical `0004` test pinning + full `0005` ORM parity, offline PG SQL, SQLite backup/restore, and real isolated PG proofs (`alembic/versions/0005_driver_performance_scorecards.py`, `tests/test_migrations.py`, `tests/test_neon_integration.py`; `3 files, +4538/-73`).
  - `11d6907` — Bandit S105 parameter rename `expected_token -> expected_default` (`alembic/versions/0005_driver_performance_scorecards.py`; `1 file, +9/-9`).
- **Contract Changes:** Single Alembic head `0005_driver_scorecards` matching all 36 `Base.metadata` tables, 11 additive CHECK constraints (phased `NOT VALID` -> `VALIDATE CONSTRAINT` on PG), 3 partial unique indexes, online `create_all` precreation idempotency + incompatible lookalike `RuntimeError`, and clean dependency-reversed `downgrade()`.
- **Evidence:**
  - Red TDD (`--expect-red`): PASS (7 failed in `tests/test_migrations.py`). Task 6 P1 PASS (44 passed, 19 skipped).
  - Live Neon PostgreSQL (`RUN_NEON_INTEGRATION_TESTS=1`, direct non-`-pooler` `LOCAL_DEV_DATABASE_URL`, isolated ephemeral non-public `neon_it_<hex>` / `neon_it_<hex>_restore` schemas with `SELECT current_schema()` verified): **18 passed, 0 failed, 0 skipped** at `4900325` + re-confirmed 4/4 `0005` PG tests at `11d6907` (including `0004->0005->0004->0005`, `lock_timeout='5s'`, `statement_timeout='30s'`, 36-table PG parity, partial unique indexes, lookalike rejection, roster-reload survival, and logical backup-and-restore into second ephemeral schema). Zero leaked `neon_it_*` schemas confirmed read-only by `@preflight`.
  - Combined Task 5 + Task 6 P2 (`run_checks.py --full-suite --security --format-check` on 16 changed `.py` files): PASS (**710 passed, 19 skipped, 0 failed**, total `691 -> 729`). `_evidence.py check` PASS (`11d69072b367`); `_receipt.py check --scoped` PASS (`17 branch changes verified`).
  - Independent verifier `@preflight` confirmed PASS (`52 passed, 0 failed`, offline PG upgrade/downgrade SQL PASS, single head `0005_driver_scorecards`). **Tasks 5 and 6 CLOSED.**
- **Unverified / Carry Forward:** None for Wave 2 storage/migrations.
- **Next Task:** Wave 3 (`/swarm` parallel pure modules): Track A (`src/samsara_csv.py`, Tasks 7–9) and Track B (`src/performance_engine.py`, Tasks 10–12) from one clean base SHA in separate `workspace="share"` worktrees with shared read-only verifier.

### Wave 3 — Pure Samsara CSV Ingestion & Performance Engine (Tasks 7–12)
- **Branch / Range:** `a01d5ead647d6dfff7e0452a0bdf771f43d424a9` -> Track A tip `1c6ecd5ff15bcf3a89571c6395a24dc8123d048f` -> Integrated Wave 3 tip `a4b94c4eae2208ba158f8a0a6a1135eaa0c723bb`.
- **Actual Routing & Isolation Note:** Native `workspace="share"` failed (`failed to share every workspace` because secondary active workspace `c:\Seattle-Hub-Scheduler-dev` is non-git). Per the roadmap's Parallel joins fallback rule, Wave 3 was explicitly serialized with identical disjoint scopes, frozen contracts, and one shared read-only verifier (`w3-verifier`, `gemini-4-neon-high`): Track A (`w3-csv`, `gemini-4-neon-medium`) ran first (1 verifier-directed fix `#30 -> #31`), then Track B (`w3-engine`, `gemini-4-neon-medium`) ran second (1 verifier-directed fix `#37 -> #38`). Coordinator `gemini-4-neon-xhigh` ran integrated P2.
- **Commits & Stats:**
  - Track A (`w3-csv`): `0f23ac97` (Task 7: `src/samsara_csv.py` +2028, `tests/test_samsara_csv.py` +406), `af43d360` (Task 8: +507/-21, +273), `0e85f23a` (Task 9: +1361/-1, `tests/test_samsara_matching.py` +487), `1c6ecd5f` (verifier fix: `shift_date` in 0-tolerance diff, cross-driver match guard, fixture `D18` deactivated-with-shifts & new-ID adoption tests; +29, +168).
  - Track B (`w3-engine`): `fcebf42e` (Task 10: `src/performance_engine.py` +370, `tests/test_performance_engine.py` +433), `b597b2f6` (Task 11: +941, `tests/test_performance_speed.py` +402), `483b2747` (Task 12: +1135/-17, `tests/test_performance_periods.py` +445, `tests/test_performance_speed.py` +41 fmt), `a4b94c4e` (verifier fix: preserve `>=`/`<` operators in hub metric normalization & all 14 `hub.csv` labels, include absent-current previous-period drivers, UTC DST delay math, punctuality numerator exclusion, strict `0.41%` mean test; +148/-18, +78, +161/-11).
- **Contract Changes:** Created pure zero-`streamlit`/zero-DB `src/samsara_csv.py` and `src/performance_engine.py` with zero cross-track imports; all 11 frozen files verified empty diff (0 bytes).
- **Evidence:** Independent verifier `@w3-verifier` confirmed disjoint scopes, empty frozen diffs, AST/no-mock audit, `ruff`/`format`/`mypy` PASS, 54/54 Wave 3 tests PASS, and read-only fixture join probe validating 14/14 computable CSV 3 hub metrics (`delta=0`) & 18/18 CSV 1 driver summaries. Coordinator integrated P2 (`run_checks.py --full-suite --security --format-check` across 23 changed `.py` files): PASS (**764 passed, 19 skipped, 0 failed**, total `691 -> 783`), `_evidence.py check` PASS (`a4b94c4eae22`), `_receipt.py check --scoped` PASS (`24 branch changes verified`).
- **Unverified / Carry Forward:** Native `workspace="share"` unavailable due to non-git secondary active workspace (will apply same serialized fallback in Wave 7 if unchanged); 19 opt-in live Neon PG tests skipped during local P2.
- **Next Task:** Wave 4 / Chat 4A (Tasks 13–15: formal parser+engine reconciliation suite `tests/test_performance_reconciliation.py`, optional cancellation details in `src/swap_routes.py`, optional verified tardiness details in `src/attendance_service.py`).

### Wave 4 / Chat 4A — Parser/Engine Reconciliation & Optional Attendance Timing (Tasks 13–15)
- **Branch / Range:** `007d408334f71babdd2035a276499198262d7f08` -> `b7419d5a6d9b94d313c8c078927cecd61494f1f0`.
- **Actual Routing:** Author `w4a` (`gemini-4-neon-high`, matches prescribed Chat 4A model; resumed cleanly after user pause checkpoint at `007d408`), independent read-only verifier `w4-verifier` (`gemini-4-neon-high`), coordinator `gemini-4-neon-xhigh`.
- **Commits & Stats:**
  - `a0c8a37` — Task 13 parser+engine reconciliation suite (`tests/test_performance_reconciliation.py`; `1 file, +756/-0`).
  - `002d137` — Task 14 optional call-out cancellation timing & Driver redaction (`src/swap_routes.py`, `tests/test_swap_routes.py`, `tests/test_role_enforcement.py`; `3 files, +484/-11`).
  - `b7419d5` — Task 15 optional verified tardiness timing & known-only minute averages (`src/attendance_service.py`, `tests/test_persistence.py`, `tests/test_availability_and_callout_ui.py`; `3 files, +741/-3`).
- **Contract Changes:**
  - Extended `CallOutRecordResponse` and call-out write/read services with optional keyword-defaulted `scheduled_start_time`/`cancelled_at`/`notice_minutes` (redacted to `None` alongside `isExcused`/`incidentCategory` for all non-Managers; zero new fields in broadcast emails).
  - Extended tardiness write/read/summary services with optional keyword-defaulted `scheduled_start_time`/`actual_arrival_time`/`minutes_late`, preserving legacy quick entry, latest `(created_at, id)` tie-break, `AttendanceConflictError` guards, and known-only minute averages.
- **Evidence:** Task 13 P1 PASS (3 passed); Task 14 Red `--expect-red` (3 failed) -> P1 PASS (53 passed); Task 15 Red `--expect-red` (3 failed) -> P1 PASS (54 passed); Chat 4A P2 (`run_checks.py --full-suite --security --format-check` across 29 changed `.py` files) PASS (**772 passed, 19 skipped, 0 failed**, total `691 -> 791`); `_evidence.py check` PASS (`b7419d5a6d9b`); `_receipt.py check --scoped` PASS (`30 branch changes verified`); independent verifier `@w4-verifier` confirmed PASS (`110 passed, 0 failed`, `ruff`/`format`/`mypy` clean).
- **Unverified / Carry Forward:** 19 opt-in live Neon PG tests skipped during local P2.
- **Next Task:** Wave 4 / Chat 4B (Tasks 16–18: `src/performance_store.py`, `src/performance_service.py` — exception CRUD/audit, single Manager read model, and coaching + frozen review snapshots).

### Wave 4 / Chat 4B — Performance Store, Unified Manager Read Model, Coaching & Frozen Reviews (Tasks 16–18)
- **Branch / Range:** `43f5291d150906eb1a779432f4a1c399e1747803` -> `b4c996aac28bac03ad166af3a5c8f32f8ce87f8c`.
- **Actual Routing:** Author `w4b` (`gemini-4-neon-high`, matches prescribed Chat 4B model), independent read-only verifier `w4-verifier` (`gemini-4-neon-high`), coordinator `gemini-4-neon-xhigh`.
- **Commits & Stats:**
  - `6732932` — Task 16 Manager-only versioned exceptions, 5 independent flags, immutable audit trail & single-source attendance reclassification (`src/performance_store.py`, `src/performance_service.py`, `tests/test_performance_exceptions.py`; `3 files, +2309/-0`).
  - `851a669` — Task 17 bounded-query Manager read model, active+stacked+archived schedule aggregation, Wave 5 `load_scorecard_ranking_inputs_in_session` adapter & worker-thread safety (`src/performance_store.py`, `src/performance_service.py`, `tests/test_performance_service.py`; `3 files, +2886/-4`).
  - `b4c996a` — Task 18 confidential coaching CRUD with optional atomic attached review & immutable `performance_review_snapshots` (`src/performance_store.py`, `src/performance_service.py`, `tests/test_performance_reviews.py`; `3 files, +1523/-1`).
- **Contract Changes:** Created zero-`streamlit` `src/performance_store.py` (flush-only, explicit `auth_context`, zero upward imports) and `src/performance_service.py` (outer transactions with `D-008` lock ordering, `session_factory` injection).
- **Evidence:** Task 16 P1 PASS (10 passed); Task 17 P1 PASS (8 passed, constant SQL query counts from 2->20 drivers, worker thread with poisoned `st.session_state`); Task 18 P1 PASS (8 passed, real SQLite trigger rollback on second-write failure); Chat 4B P2 (`run_checks.py --full-suite --security --format-check` across 34 changed `.py` files) PASS (**798 passed, 19 skipped, 0 failed**, total `691 -> 817`); `_evidence.py check` PASS (`b4c996aac28b`); `_receipt.py check --scoped` PASS (`35 branch changes verified`); independent verifier `@w4-verifier` confirmed PASS (`26 passed, 0 failed`, `ruff`/`format`/`mypy` clean).
- **Unverified / Carry Forward:** 19 opt-in live Neon PG tests skipped during local P2.
- **Next Task:** Wave 4 / Chat 4C (Task 19: `src/scorecard_export.py`, `src/performance_service.py`, `tests/test_scorecard_export.py` — strict Manager-only employee print allowlist & self-contained `@media print` HTML).
