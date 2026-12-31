# Option 3 · Week-to-Week Scheduling Consistency Remediation — Milestone Handoff

**Branch:** `feat/schedule-consistency` · **Base `main`:** `d475459c5ba5f4efb2057706a850da9c7ddf2899` · **Reviewed Starting `HEAD`:** `0d867a1bc061339b4e577608149fac2910352666`  
**Prior Milestone Archive (`D-015`):** [ROADMAP-samsara-crosscheck-d475459.md](archive/ROADMAP-samsara-crosscheck-d475459.md) (`blob abb68b095de2abf46374b7d98616559b5202d476`) · [HANDOFF-samsara-crosscheck-d475459.md](archive/HANDOFF-samsara-crosscheck-d475459.md) (`blob 86593091b87fc040cb9b6c40547c105c9fcc528a`)  
**Active Plan & Spec:** [docs/ROADMAP.md](ROADMAP.md) · [docs/specs/schedule-consistency.md](specs/schedule-consistency.md) · **Decisions:** [docs/DECISIONS.md](DECISIONS.md) (`D-013a`, `D-013c`, `D-016` + 2026-12-30 Owner Clarification Addendum)

## Scope & Authorization
- **Authorized Local Scope:** Implement Waves 1–2 (Tasks 1–13), verify the integrated branch at every boundary (1A, 1B, 1C, 2A, 2B, 2C), and freeze a clean candidate SHA for separate Wave 3 independent adversarial review (Task 14).
- **Explicitly Excluded / Owner-Retained:** Task 14 independent verdict, merge to `main`, push, deployment, live preview, production comparison, activation, migrations (`alembic/`, `src/database.py` untouched), interactive board changes (`src/ui/interactive_board/` untouched), `weight_vehicle_consistency` changes, and deferred unrelated cleanup `F-14`–`F-20`.
- **Ordinary-Solver Policy Impact Flag (Required for Separate Owner Review):** Enforcing shared structured driver requirements before coverage (Decision 1 / R-7) applies even when `SCHEDULE_CONSISTENCY_ENABLED` is `false` or unset; quantify and report this ordinary-solver delta separately for owner sign-off.

## Owner Decisions Locked (2026-12-30)
1. **Driver Requirements Before Coverage (All 6 Paths):** Enforce recorded availability, required days off, approved PTO, recorded minimum weekend days off, No Gaps (at most one new contiguous block start per scheduling week plus a genuine real-date carry-in; Friday–Monday may repeat across weeks/cycles; never join unrelated dates across the grid; vehicle preferences and free-text notes are not mandatory requirements), qualifications, daily limits, capacity, 6-day fatigue, and locks before coverage for regulars and automatic fill-ins in both ranked and Fair-Share modes and both consistency flag states. Maximize final post-fill-in coverage among compliant plans, then apply active ranking/attendance policy at equal coverage. Voluntary one-seat open-shift pickup stays strictly inside the existing Swap Portal request + Manager approval flow without altering future availability or waiving safety/qualification/PTO/role/conflict checks.
2. **Ranking Switch Parity (`D-013c` / `F-09`):** Confirmed deliberate `ranking_policy.enabled=False` runs Legacy Fair-Share (with consistency when enabled); deliberate `use_rank_priority_mode=False` opt-out preserved; any failed policy read or missing/incomplete/invalid snapshot aborts closed with zero DB/draft writes.
3. **Per-Driver & Fleet Weekend Rest:** Enforce recorded minimum weekend days off on new assignments per driver and fleet-wide, accounting for frozen work once, keeping historical exceptions visible, and never transferring shortfalls between drivers.
4. **Stable Shifts Before Vehicles + Compliant Reference:** Prioritize stable weekdays and shift windows before usual/preferred vans (`weight_vehicle_consistency` unchanged); report 3-point consecutive-day and 2-point preferred-vehicle diagnostic thresholds separately; lock coverage and weekly allocations from the verified requirements-compliant ordinary solve AFTER final post-fill-in coverage and ranking (pre-Pass-2 gain never waives parity; pre-remediation behavior kept strictly as a separate impact comparison).

## Setup & Preflight (Pre-Wave 1)
- **Entry Receipt Gate:** `_receipt.py check --scoped` at `0d867a1bc061` — **PASS (`exit 0`, 15 branch changes verified, clean working tree)**.
- **Repository Check:** Branch `feat/schedule-consistency`, `main` & `merge-base` = `d475459c5ba5`, `HEAD` = `0d867a1bc061`, clean working tree (3 unrelated prior worktrees preserved untouched).
- **Archive & Install Verification:** Archived D-015 `ROADMAP.md` and `HANDOFF.md` verified byte-identical to `d475459` blobs (`abb68b095de2...`, `86593091b87f...`); installed owner plan `docs/ROADMAP.md` and `docs/specs/schedule-consistency.md` (preserving all 4 source input files untouched); appended 2026-12-30 Owner Clarification Addendum to `docs/DECISIONS.md`; aligned `docs/INVARIANTS.md` without erasing history.
- **Format Preflight (21 Planned Target `.py` Files):** `ruff check` **PASS (`exit 0`)** on all 21 files; `ruff format --check` clean on 19 of 21 files; pre-existing format debt noted on `src/guardrails.py` and `tests/test_guardrails.py` (Chat 1C to land a mechanical format prep commit first if those files are edited, per `AGENTS.md` §5.2). Frontend build diff vs `main` and working tree: **PASS (`exit 0`)**.
- **Setup Validation:**
  - `validate_roadmap.py --strict-done docs/ROADMAP.md` — **PASS (`exit 0`, 7 chat boundaries, 14 tasks)**
  - `spec_check.py --roadmap docs/ROADMAP.md --base main` — **PASS (`exit 0`, 2 spec files, 15 requirements)**

## Coordination Roster & Model Tracking
- **Mode:** Native Swarm board (1 coordinator, 1 shared read-only `@verifier`, 6 sequential single-writer boundary workers `1A`–`2C`; zero concurrent writers).
- **Model Ledger:**
  - `coordinator`: Started on `Gemini Neon (XHigh)`; switching to `Orchestrator (Carbon)` (`gemini-pro-orchestrator`) upon swarm creation per owner instruction.
  - `verifier` *(shared read-only)*: `Gemini Carbon (High)` (`gemini-4-carbon-high`).
  - `worker-1a` *(Tasks 1–3)*: Planned & actual `Gemini Neon (Medium)` (`gemini-4-neon-medium`).
  - `worker-1b` *(Tasks 4–5)*: Planned & actual `Gemini Neon (Medium)` (`gemini-4-neon-medium`).
  - `worker-1c` *(Task 6)*: Planned & actual `Gemini Neon (High)` (`gemini-4-neon-high`).
  - `worker-2a` *(Tasks 7–9)*: Planned & actual `Gemini Carbon (Medium)` (`gemini-4-carbon-medium`).
  - `worker-2b` *(Tasks 10–11)*: Planned & actual `Gemini Carbon (Medium)` (`gemini-4-carbon-medium`).
  - `worker-2c` *(Tasks 12–13)*: Planned & actual `Gemini Neon (Medium)` (`gemini-4-neon-medium`).

---
*Boundary deltas for 1A, 1B, 1C, 2A, 2B, and 2C will be appended below in order.*

## Wave 1 / Chat 1A: Live Safety, Promotion Guards, Prior-Cycle History & Freeze (Tasks 1–3 — Complete)
- **Model Verification:** `coordinator` (`Orchestrator (Carbon)`), `verifier` (`Gemini Carbon (High)` — PASS on re-audit #10 after #6 bounce-back resolved), `worker-1a` (`Gemini Neon (Medium)`).
- **Commits (`98e876a..281bb87aa1c0`):**
  - `6a4a46c` — Task 1 (`F-02` / A1): `src/state_persistence.py (+19/-2)`, `src/ui/control_panel_tab.py (+54/-18)`, `src/ui/sidebar.py (+24/-7)`, `tests/test_solver_consistency.py (+370/-1)` (`4 files, +440/-27`).
  - `b3d8a70` — Task 2 (`F-03` / A1): `src/schedule_manager.py (+58/-16)`, `src/ui/draft_sandbox_tab.py (+5/-0)`, `tests/test_draft_and_master_ui.py (+122/-0)`, `tests/test_schedule_consistency.py (+140/-0)` (`4 files, +309/-16`).
  - `c5ea6ab` — Task 3 (`F-05`, `F-10` / A2): `src/state_persistence.py (+68/-6)`, `src/ui/sidebar.py (+8/-4)`, `tests/test_solver_consistency.py (+337/-0)` (`3 files, +403/-10`).
  - `6112c1b` — Verifier fix (Finding 1 + 4a, `F-02` / A1; authorized scope expansion `src/ui/availability_rules_tab.py`): `src/ui/availability_rules_tab.py (+25/-6)`, `tests/test_availability_and_callout_ui.py (+65/-0)`, `tests/test_solver_consistency.py (+201/-31)` (`3 files, +254/-37`).
  - `2d91561` — Verifier fix (Finding 2 + 4b, `F-03` / A1): `src/schedule_manager.py (+12/-5)`, `tests/test_draft_and_master_ui.py (+82/-18)`, `tests/test_schedule_consistency.py (+9/-0)` (`3 files, +80/-23`).
  - `281bb87` — Verifier fix (Finding 3 + 4c, `F-05` / A2): `src/state_persistence.py (+20/-5)`, `tests/test_solver_consistency.py (+55/-5)` (`2 files, +65/-10`).
- **Behavioral Summary:** `_persist_and_sync_state_async(re_solve=True)` aborts before opening the write transaction on any non-solution status and `_persist_and_sync_state` returns `ScheduleResult | None` without mutating session state; Sidebar, Control Panel (deferring `id=5` writes until solve success), and Availability & Rules (preserving staged PTO) display `st.error` instead of `st.success`. `_initialize_new_draft_result` rejects failed immediate solves before `id=2` save, and `_reject_non_solution_schedule_status` rejects empty, bare-`DRAFT`, separator/paren `DRAFT` variants, `UNKNOWN`, `UNASSIGNED`, unsolved `BASELINE`, `SUMMARY ONLY`, `RANKING_*`, and `CONSISTENCY_ABORTED` while preserving valid solved/imported/restored/cloned/manual/Control-Panel-baseline `OPTIMAL` schedules. Roll-forward rebuilds `prev_fleet` and crew sizes strictly from `prev_grid_tuples` overlaid with `prev_assigns`, clears all three same-cycle inputs (`previous_result`, `previous_assignments`, `previous_metadata`) on cycle mismatch, and retains `base_for_draft` in Sidebar Draft solves whenever `freeze_before_day_idx > 0`.
- **Stage 2 Gate at `281bb87aa1c0` (17 changed `.py` targets, duration 27m04s):**
  - `validate_roadmap.py --strict-done docs/ROADMAP.md` — **PASS (`exit 0`, 7 boundaries, 14 tasks)**
  - `spec_check.py --roadmap docs/ROADMAP.md --base main` — **PASS (`exit 0`, 2 specs, 15 reqs)**
  - `run_checks.py --full-suite --security --format-check` — **PASS (`exit 0`, `1739 passed, 26 skipped`, `0 failed`; Test Count `1673 -> 1765`; compile, import smoke, ruff lint/format/security, mypy all pass)**
  - `_evidence.py check` — **PASS (`exit 0`, 17 changed source targets)**
  - `_receipt.py check --scoped` — **PASS (`exit 0`, 18 branch changes verified, clean tree)**
  - Frontend build diff (`main...HEAD` and working tree) — **PASS (`exit 0`)**
  - Skipped tests: 26 opt-in PostgreSQL integration/migration tests (`LOCAL_DEV_DATABASE_URL` unset).
- **Unresolved / Carry-Forward to 1B:** 3 existing tests currently seed `RankingPolicyConfigORM(id=1, enabled=False)` expecting `RANKING_UNAVAILABLE`; Chat 1B Task 5 (`F-09`) must update those 3 tests to trigger real ranking load errors/incomplete snapshots while turning `enabled=False` into the positive `D-013c` Legacy Fair-Share consistency test.

## Wave 1 / Chat 1B: Zero-Migration Flag Persistence, Fail-Closed Gate & `D-013c` Policy Parity (Tasks 4–5 — Complete)
- **Model Verification:** `coordinator` (`Orchestrator (Carbon)`), `verifier` (`Gemini Carbon (High)` — PASS on re-audit #20 after #16 bounce-back resolved), `worker-1b` (`Gemini Neon (Medium)`).
- **Commits (`54807e2..341d117`):**
  - `c218ff2` — Task 4 (`F-04`, `F-23` / A3; authorized scope expansion `src/history_store.py`): `src/history_store.py (+25/-0)`, `src/models.py (+4/-1)`, `src/schedule_manager.py (+10/-0)`, `src/solver.py (+10/-2)`, `src/state_persistence.py (+9/-0)`, `tests/test_schedule_consistency.py (+16/-0)`, `tests/test_solver_consistency.py (+321/-43)` (`7 files, +395/-46`).
  - `0dd5eb8` — Task 5 (`F-09` / `D-013c` / A3; authorized scope expansion `tests/test_draft_and_master_ui.py`): `src/schedule_manager.py (+99/-7)`, `src/solver.py (+55/-3)`, `src/state_persistence.py (+33/-8)`, `src/ui/control_panel_tab.py (+76/-16)`, `src/ui/draft_sandbox_tab.py (+83/-16)`, `src/ui/sidebar.py (+40/-7)`, `tests/test_draft_and_master_ui.py (+5/-2)`, `tests/test_solver_consistency.py (+158/-8)` (`8 files, +549/-67`).
  - `341d117` — Verifier fix (Findings 1–3 from #16): `src/history_store.py (+33/-10)`, `src/schedule_manager.py (+4/-0)`, `src/state_persistence.py (+4/-0)`, `src/ui/control_panel_tab.py (+8/-2)`, `src/ui/draft_sandbox_tab.py (+8/-2)`, `src/ui/sidebar.py (+4/-0)`, `tests/test_solver_consistency.py (+922/-56)` (`7 files, +983/-70`).
- **Behavioral Summary:** `is_schedule_consistency_kill_switched()` fails closed for both unset and non-truthy `SCHEDULE_CONSISTENCY_ENABLED` on live routes (`not shadow_evaluation`), while allowing explicit Manager `shadow_evaluation=True`. `enable_schedule_consistency` persists zero-migration in `ActiveScheduleMetadataORM(id=5)` across unrelated email/roster/stack updates and hydrates into `load_persistent_app_state` (strictly gated on `if ctx.is_manager:` to prevent Driver leakage), `FleetScheduleSolver.from_db_session`, and `_refresh_session_cache_from_db`. Typed `RankingLoadResult` propagates across all 6 solver entry points (preserving exact 6-site AST parity and `test_stacking_and_control_panel.py` `dict | None` test-double compatibility) so deliberate `ranking_policy.enabled=False` runs Legacy Fair-Share consistency without mutating `use_rank_priority_mode`, while DB/read/corrupt-row errors (`SQLAlchemyError`, `ValueError`, `TypeError`, `KeyError`, `ArithmeticError`, never swallowing `AuthorizationError`) fail closed as `RANKING_UNAVAILABLE`; `_ranking_rerun_memo` is bypassed when `return_load_result=True`. Positive consistency tests now explicitly set `SCHEDULE_CONSISTENCY_ENABLED="true"`, and the 3 former `enabled=False` abort tests now trigger real DB table drops/errors.
- **Stage 2 Gate at `341d117a02a8` (18 changed `.py` targets; note initial run hit default 1800s timeout, re-run with `VERIFY_TIMEOUT_SECONDS=3000` passed in 32m58s):**
  - `validate_roadmap.py --strict-done docs/ROADMAP.md` — **PASS (`exit 0`, 7 boundaries, 14 tasks)**
  - `spec_check.py --roadmap docs/ROADMAP.md --base main` — **PASS (`exit 0`, 2 specs, 15 reqs)**
  - `run_checks.py --full-suite --security --format-check` — **PASS (`exit 0`, `1746 passed, 26 skipped`, `0 failed`; Test Count `1673 -> 1772`; compile, import smoke, ruff lint/format/security, mypy all pass)**
  - `_evidence.py check` — **PASS (`exit 0`, 18 changed source targets)**
  - `_receipt.py check --scoped` — **PASS (`exit 0`, 19 branch changes verified, clean tree)**
  - Frontend build diff (`main...HEAD` and working tree) — **PASS (`exit 0`)**
  - Skipped tests: 26 opt-in PostgreSQL integration/migration tests (`LOCAL_DEV_DATABASE_URL` unset).
- **Runtime Note & Unresolved Carry-Forward:** `tests/test_solver_consistency.py` alone took `607.48s` (`10m07s`, `39 passed`), pushing the full suite just over `1800s`; use `VERIFY_TIMEOUT_SECONDS=3600` for subsequent Stage 2 runs (and consider deterministic seeding/budgets in Wave 2C Task 13 without weakening assertions). Minor note from verifier #24: in `test_f09_d013c_ui_sites_3_to_6_and_shadow_policy_off_vs_db_error`, Phase A exercises Sites 3, 4, and 5 (Shadow UI and Site 6 tested in Phase B). Also note `src/guardrails.py` and `tests/test_guardrails.py` carry pre-existing `ruff format` debt (land a standalone mechanical format prep commit before editing either file in Chat 1C).

## Wave 1 / Chat 1C: Voluntary One-Seat Pickup Exception (Task 6 — Complete; **Wave 1 Complete**)
- **Model Verification:** `coordinator` (`Orchestrator (Carbon)`), `verifier` (`Gemini Carbon (High)` — PASS on re-audit #34 after #30 bounce-back resolved), `worker-1c` (`Gemini Neon (High)`).
- **Commits (`4190082..6af92d3`):**
  - `a9d81f0` — Task 6 (`R-8` / A9, Gaps A–D; authorized scope expansion `tests/test_board_actions.py` to seed `id=5` without touching `src/board_actions.py`): `src/swap_routes.py (+425/-14)`, `tests/test_board_actions.py (+24/-0)`, `tests/test_swap_routes.py (+1386/-0)` (`3 files, +1835/-14`).
  - `445c367` — Task 6 (`R-8` / A9, Gap E): `src/ui/swap_portal_tab.py (+150/-6)`, `tests/test_swap_portal_ui.py (+248/-0)` (`2 files, +398/-6`).
  - `ebec4bd` — Verifier fix (Finding 2 from #30): `src/swap_routes.py (+27/-12)`, `tests/test_swap_routes.py (+139/-0)` (`2 files, +166/-12`).
  - `6af92d3` — Verifier fix (Findings 1 & 3 from #30): `src/ui/swap_portal_tab.py (+148/-23)`, `tests/test_swap_portal_ui.py (+257/-61)` (`2 files, +405/-84`).
- **Behavioral Summary:** Server-side pickup validation in `src/swap_routes.py` now enforces 2-crew qualification fail-closed across Primary (`id=1` + `id=5`) and Stacked (`id=3`) blocks, ISO-date-scoped approved `time_off` `SwapRequest` + Primary/Stacked `unavailable_days` blackouts (preserving normal weekday-off/shift-window voluntary exceptions per `R-8` Scenario 1), real-date `<= 6` consecutive-day streaks across `id=1`, `id=3`, and adjacent `id=4` archive snapshots (excluding `CALLED OUT`/synthetic cells), strict `allow_called_out=False` / active-vehicle / Seat-2 / active-roster open-seat binding (`D-009`, zero regression on swaps/giveaways/reverts/`D-010` backfill), fresh `.execution_options(populate_existing=True)` reads on `id=4`/`id=5`/`Approved` `SwapRequest` (plus legacy `weekOf=""` -> Primary), and `D-008` lock ordering (`Meta(1) -> Meta(3)` locked, `Meta(4)`/`Meta(5)` unlocked after). Swap Portal `_evaluate_queue_request_eligibility` loads unfiltered `all_swap_requests`, checks cross-cycle archive streaks scoped to `d2_iso`, and checks live `id=5` `driver_two_person_qualified` ahead of stale Stacked `driver_profiles`. Zero edits to `src/guardrails.py`, `tests/test_guardrails.py`, or `src/board_actions.py`.
- **Stage 2 Gate at `6af92d3cec86` (23 changed `.py` targets, duration 34m18s, `VERIFY_TIMEOUT_SECONDS=3600`):**
  - `validate_roadmap.py --strict-done docs/ROADMAP.md` — **PASS (`exit 0`, 7 boundaries, 14 tasks)**
  - `spec_check.py --roadmap docs/ROADMAP.md --base main` — **PASS (`exit 0`, 2 specs, 15 reqs)**
  - `run_checks.py --full-suite --security --format-check` — **PASS (`exit 0`, `1753 passed, 26 skipped`, `0 failed`; Test Count `1673 -> 1779`; compile, import smoke, ruff lint/format/security, mypy all pass)**
  - `_evidence.py check` — **PASS (`exit 0`, 23 changed source targets)**
  - `_receipt.py check --scoped` — **PASS (`exit 0`, 24 branch changes verified, clean tree)**
  - Frontend build diff (`main...HEAD` and working tree) — **PASS (`exit 0`)**
  - Skipped tests: 26 opt-in PostgreSQL integration/migration tests (`LOCAL_DEV_DATABASE_URL` unset).
- **Carry-Forward to Wave 2A:** Verifier #36 flagged 2 legacy assertions in `tests/test_solver.py` (`lines 2335/2414-2427` and `2500-2505`, `c_can_work_saturday=False`) that expressly assert the superseded pre-Decision-1 rule (`Coverage > min_weekend_days_off`); Task 7 must preserve their original evidence, document the conflict, and replace them with equally strict checks asserting the 4 Saturday seats stay `OPEN_SHIFT_LABEL` (`28 -> 24` ordinary-solver delta flagged for owner review).
