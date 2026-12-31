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
