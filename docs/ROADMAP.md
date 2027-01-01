# Option 3 · Week-to-week scheduling consistency and driver requirements

**Execution plan for `feat/schedule-consistency`** · Reviewed commit `0d867a1bc061` · Base `d475459c5ba5` · `docs/specs/schedule-consistency.md` · 14 tasks including independent review

> [!IMPORTANT]
> **Owner decisions for the remediation**
> 1. A driver may receive fewer automatic shifts when a requirement limits what fits. Enforce structured requirements before coverage. Among valid schedules, fill the most seats after eligible fill-ins. At equal coverage apply ranking and attendance policy, including existing tier rules. A rank increase can improve priority among eligible drivers. It never overrides their restrictions.
> 2. Deliberately turning rankings off selects Legacy Fair-Share. A failed policy read or missing required ranking data stops the solve without a write.
> 3. Protect weekend rest for each driver and the fleet. No Gaps permits a continuous Friday–Monday block across a boundary. Check real dates and carry-in. Do not turn two separate runs into a valid block by rewarding adjacent pairs.
> 4. With consistency enabled, protect stable days and shift times before the usual or preferred vehicle. An open shift outside a driver’s usual pattern requires that driver’s voluntary request and the existing approval process.

## How to use the baseline

The priority order is a change to scheduling policy. During setup, append a scoped clarification to `docs/DECISIONS.md` and reconcile `docs/INVARIANTS.md` for D-013a and D-016. Preserve their history and every unrelated rule. Record implementation scope separately from release approval.

1. **Build the valid choices.** Apply structured driver rules to regulars and automatic fill-ins across all six routes, even when consistency or rankings are off. Preserve qualifications, daily limits, capacity, PTO, protected history, manual locks and fatigue limits across weeks and cycles. Read recurring restrictions from actual fields. Never infer a rule from free-text notes or turn a vehicle preference into a hard requirement. Keep optional preferences distinct from explicit requirements.
2. **Choose the allocation.** Optimize final coverage including qualified fill-ins. Compare equal-coverage choices under the applicable ranking or Fair-Share policy. Retain shift floors and targets among feasible assignments. If a target conflicts with a requirement, report the driver’s shortfall and leave any unavoidable vacancy open. A vacancy is a valid scheduling outcome. If optimality is unproven, report it honestly. Do not mislabel a timeout as proof a seat cannot be filled.
3. **Protect that allocation.** The reference is the verified, requirements-compliant ordinary solve on the same inputs. Preserve its individual weekly counts and final coverage during consistency and vehicle selection. An early seat gain is never sufficient to redistribute shifts. A verified better final coverage option belongs in the allocation decision before the lock and requires a fresh policy check. Compare old behavior separately for impact reporting. Never reuse incompatible old totals as constraints or as fallback.
4. **Optimize consistency, then vehicles.** Lock the best accepted weekday and shift-window result before vehicle preferences. Keep qualified assignments feasible. Report the 3-point consecutive-day and 2-point preferred-vehicle diagnostic thresholds separately. A required block must have zero new gaps regardless of an average. No automatic waiver or release approval.
5. **Keep consent separate.** A voluntary pickup is specific to the requested open seat. It does not modify the driver’s future availability. No automatic fill-in, manager convenience change or old request supplies consent. Existing frozen conflicts stay untouched and visible. If they prevent a safe result, return a clear failure without writes.

The environment switch disables the consistency optimization only. Turning it off retains the shared driver rules. Even a release with consistency disabled changes the ordinary solver, so report that impact for separate owner review. No merge, push, deployment or activation is part of this plan.

## Spec Changes

- **R-SCHEDULE-CONSISTENCY-1** *(add)*: Abort live DB mutations, draft overwrites, stacking, and primary activation on any non-solution status (`INFEASIBLE`, `TIMEOUT`, `MODEL_INVALID`, `UNKNOWN`, `RANKING_*`, `CONSISTENCY_ABORTED`, including `DRAFT`-prefixed statuses) and display explicit UI errors.
- **R-SCHEDULE-CONSISTENCY-2** *(add)*: Reconstruct prior-cycle Primary blocks from their historical active fleet (preserving newly grounded/removed vehicles for 6-day fatigue and Stage 3B memory), omit prior-cycle `previous_metadata` on roll-forward, and retain `base_for_draft` for Sidebar mid-cycle freeze when `preserve_existing=False`.
- **R-SCHEDULE-CONSISTENCY-3** *(add)*: Persist `SolverConfig.enable_schedule_consistency` zero-migration in metadata row `id=5` across all 6 entry points, fail closed on live routes whenever `SCHEDULE_CONSISTENCY_ENABLED` is unset or falsy, and distinguish intentional `ranking_policy.enabled=False` (`D-013c`) from missing/corrupt snapshots.
- **R-SCHEDULE-CONSISTENCY-4** *(add)*: Lock the validated compliant reference after the coverage and allocation decision, reject unverified ranking fallbacks, and abort without a write when there is no safe result.
- **R-SCHEDULE-CONSISTENCY-5** *(add)*: Account for frozen-week weekend slack, enforce per-driver weekend-rest non-regression, detect Tier 2 spillover rank inversions (`D-013a`), fix `strict_shift_type=False` Stage 1 bounds, and enforce strict `time_limit_seconds` parity between live and shadow solves.
- **R-SCHEDULE-CONSISTENCY-6** *(add)*: Surface ranking/solver aborts and invalidate stale Draft revisions in the Manager-only read-only shadow UI, and enforce deterministic CP-SAT test integrity proving non-fallback Stage 3B execution across T01–T21.
- **R-SCHEDULE-CONSISTENCY-7** *(add)*: Enforce driver requirements, including genuine cross-week blocks, in every automatic path before comparing final coverage and applying rank at equal coverage.
- **R-SCHEDULE-CONSISTENCY-8** *(add)*: Preserve a voluntary, authorized exception for one specific open shift without changing standing rules or bypassing safety checks.
- **R-SCHEDULE-CONSISTENCY-9** *(add)*: Protect consistent weekdays and shift windows before optimizing repeated or preferred vehicle assignments.

## Acceptance Checks

- **A1:** Failed live re-solves, failed draft creation, and non-solution or `DRAFT`-prefixed statuses never mutate live DB dates, fleet, drivers, drafts, stacked blocks, or primary schedules and always display explicit errors. — *Try:* Trigger `RANKING_UNAVAILABLE` and `INFEASIBLE` on live roll-forward, draft creation, stacking, and primary activation. Verify zero DB mutations and error banners. — *Spec:* R-SCHEDULE-CONSISTENCY-1
- **A2:** Rolling forward live schedules with a newly grounded van preserves all prior-cycle shifts for 6-day fatigue and consistency memory without false same-cycle preservation, and Sidebar Draft mid-cycle freeze works with `preserve_existing=False`. — *Try:* Roll forward Primary from `C2` to `C3` grounding an active `C2` van with `preserve_existing=True`, and solve a frozen Draft from Sidebar with `preserve_existing=False`. — *Spec:* R-SCHEDULE-CONSISTENCY-2
- **A3:** `enable_schedule_consistency` persists across DB reloads on all 6 solver entry points when `SCHEDULE_CONSISTENCY_ENABLED=true`, both `false` and unset `SCHEDULE_CONSISTENCY_ENABLED` turn off consistency while retaining the shared driver requirements on live routes, and intentional `ranking_policy.enabled=False` runs Legacy consistency while DB failures abort closed. — *Try:* Save config, reload from DB, test `true`/`false`/unset env across entry points, and compare `policy.enabled=False` vs. DB load failure. — *Spec:* R-SCHEDULE-CONSISTENCY-3
- **A4:** Early coverage gains cannot bypass the compliant reference’s weekly allocations (including Fill-In parity and unrelated-shift cases), and an unranked baseline Stage 1/2 fallback never overwrites Stage 3A or returns `FEASIBLE` when both ranking stages fail. — *Try:* Run controlled Fill-In parity, unrelated-driver shift loss, unranked-baseline + ranked-3A, and dual-ranking-failure tests. — *Spec:* R-SCHEDULE-CONSISTENCY-4
- **A5:** Mid-cycle Week 2 freeze with locked Week 1 weekend slack, per-driver weekend-rest non-regression, Tier 2 spillover rank inversions, `strict_shift_type=False`, and `6s`/`12s`/`15s` live vs. shadow budget parity all pass without wall-clock overruns. — *Try:* Run frozen-W1 weekend test, individual weekend swap test, Tier 2 spillover audit test, `strict_shift_type=False` solve, and paired `6s`/`12s`/`15s` live vs. shadow timing checks. — *Spec:* R-SCHEDULE-CONSISTENCY-5
- **A6:** Manager-only read-only Shadow UI rejects non-Managers, surfaces `RANKING_UNAVAILABLE` aborts clearly, and clears stale comparisons after Draft edits with zero publish controls. — *Try:* Invoke shadow UI as Driver (denied) and Manager (allowed), trigger missing rankings, edit Draft, and verify stale results clear. — *Spec:* R-SCHEDULE-CONSISTENCY-6
- **A7:** Deterministic Stage 2 (`run_checks.py --full-suite --security --format-check`), `_evidence.py check`, `spec_check.py`, forced-fallback proof, accelerated 8-week/12-week local replay, rollback checks, and isolated independent re-review all pass on committed `HEAD`. — *Try:* Run fresh Stage 2 without `--reuse-stage2`, confirm `_evidence.py check`, verify T01–T21 fail if Stage 3B is stubbed, and review the sanitized preview checklist before sign-off. — *Spec:* R-SCHEDULE-CONSISTENCY-6
- **A8:** Automatic results respect every recorded driver requirement even if the driver receives fewer shifts. — *Try:* Prohibit Saturday, split availability with a Wednesday blackout and require No Gaps. Accept a repeating Friday–Monday run across actual dates, reject two new runs in one week and check adjacent cycles. Prove ten compliant seats beat nine even when nine favors a higher rank. At equal coverage the eligible higher rank wins, subject to existing tier and attendance rules. — *Spec:* R-SCHEDULE-CONSISTENCY-7
- **A9:** Only an explicitly requested and approved pickup can make a one-shift exception to the driver’s normal schedule. — *Try:* Approve a requested Saturday, confirm the next Saturday stays off, then reject an unauthorized, stale, unqualified, double-booked or seventh-day pickup. — *Spec:* R-SCHEDULE-CONSISTENCY-8
- **A10:** The usual van cannot displace a better shift pattern. — *Try:* Compare Tuesday morning on another qualified van with a changed day or shift on the usual van. Verify the day and shift win, then show the preferred van can win a true tie. — *Spec:* R-SCHEDULE-CONSISTENCY-9

## Roles & Access Control

| Role | Allowed on Consistency & Shadow Surfaces | Denied (Server-Enforced) |
|---|---|---|
| **Unauthenticated / `None`** | None | All solves, persistence writes, stack/publish actions, and `run_consistency_shadow_comparison` raise `AuthorizationError` |
| **Driver** | View redacted published schedules and request a specific open shift through the existing portal | Self-approval, all solves, consistency flags, Draft Sandbox, and `run_consistency_shadow_comparison` raise `AuthorizationError`. Logout/demotion scrubs all `draft_consistency_*` and checkbox keys |
| **Dispatch Manager** | Review voluntary pickup requests under existing rules. Read-only isolated shadow comparison (even when feature flag is off). Live/draft/stack consistency solves only when `SCHEDULE_CONSISTENCY_ENABLED=true` | Cannot bypass Amendment #1–#3 gates, publish/stack non-solution statuses, or override unset/false env kill switch on live routes |

## Audit Coverage

Independent review at `feat/schedule-consistency` (`0d867a1bc061` vs. `d475459c5ba5`) verified:
- **Seam grep across `app.py`, `src/`, and `src/ui/`:** All 6 production `FleetScheduleSolver` call sites (`state_persistence.py`, `schedule_manager.py`, `control_panel_tab.py` ×2, `draft_sandbox_tab.py`, `sidebar.py`), all `SolverConfig` constructors/serializers/DB loaders (`database.py`, `serialization.py`, `state_persistence.py`, `solver.py`, `sidebar.py`), all `build_next_block_schedule_for_stack` callers (`components.py`, `draft_sandbox_tab.py`), all ranking loaders (`schedule_manager.py`, `availability_rules_tab.py`, `control_panel_tab.py`, `draft_sandbox_tab.py`), and `purge_manager_only_session_keys` exit paths (`auth.py`, `app.py`, `schedule_manager.py`).
- **Additional audit before edits.** Verify the current paths through `src/models.py`, `src/solver.py`, `src/solver_consistency.py`, `src/schedule_consistency.py`, `src/guardrails.py`, `src/swap_routes.py` and their UI callers, tests and data loaders. Check real field meanings, defaults, status validation, frozen inputs and cross-cycle history. Run format preflight on all touched Python files. Prior evidence predates this policy.
- **Unmodified boundaries:** `alembic/`, `src/database.py`, and `src/ui/interactive_board/` remain untouched (`D-016` zero-migration constraint).
- **External evidence still outstanding.** Live Neon, a real roster and browser walkthrough were outside the original review. Keep this run offline. Record skipped checks and unresolved limits.

## Wave 1: Live safety, configuration and voluntary pickups (Sequential — 3 chats)

### Chat 1A: Atomic Non-Solution Guards, Prior-Cycle History & Freeze Fixes

**Model:** Gemini 4 Neon (Medium) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. If it exits non-zero, stop and report its output.
Before Task 1, verify the D-015 archive and the installed owner roadmap, spec, decision clarification, invariants and new handoff. Run setup once, validate and commit it separately.
Execute Wave 1 / Chat 1A (Tasks 1–3) from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run Red proof (`--expect-red`) then Stage 1 and commit each concern atomically. At handoff, run Stage 2 (`--full-suite --security --format-check`) and `_evidence.py check` (trigger: persisted DB transaction & live-schedule integrity change). Record results in @docs/HANDOFF.md and commit.
```

#### Task 1: Abort Live DB Writes and Surface Errors on Failed Re-Solve
- **Model:** Gemini 4 Neon (Medium) — delicate DB transaction boundary and live-schedule state-sync contract across `state_persistence.py`, `sidebar.py`, and `control_panel_tab.py`.
- **Files:** `docs/specs/schedule-consistency.md` *(verify — R-1 scenarios)*, `src/state_persistence.py` *(edit — return early on non-solution)*, `src/ui/sidebar.py` *(edit — surface failed solve error)*, `src/ui/control_panel_tab.py` *(edit — surface failed solve error)*, `tests/test_solver_consistency.py` *(edit — DB immutability & UI error tests)*
- **Closes:** F-02
- **Serves:** A1
- **Outcome & Guardrails:** When `re_solve=True` returns a non-solution status, `_persist_and_sync_state_async` returns before opening the write transaction (leaving `CycleDateConfigORM`, fleet, drivers, and assignments untouched) and Sidebar/Control Panel display `st.error` instead of `st.success`. Follows `docs/INVARIANTS.md`.
- **Verification:** Red proof via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_solver_consistency.py`, then Stage 1 via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/state_persistence.py src/ui/sidebar.py src/ui/control_panel_tab.py tests/test_solver_consistency.py` (high-risk live DB persistence contract — requires Stage 2 at Chat 1A handoff).

#### Task 2: Guard Draft Creation, Stacking, and Primary Activation Against Non-Solution Statuses
- **Model:** Gemini 4 Hydrogen (High) — spec-driven validation guard across draft creation, stacking, and primary promotion following existing `is_solution_status` patterns.
- **Files:** `docs/specs/schedule-consistency.md` *(edit — R-1 draft/stack/publish scenarios)*, `src/ui/draft_sandbox_tab.py` *(edit — reject failed immediate draft)*, `src/schedule_manager.py` *(edit — reject non-solution stack/activate)*, `tests/test_schedule_consistency.py` *(edit — status guard unit tests)*, `tests/test_draft_and_master_ui.py` *(edit — draft creation abort test)*
- **Closes:** F-03
- **Serves:** A1
- **Outcome & Guardrails:** `_initialize_new_draft_result` rejects non-solution statuses before DB save (preserving any existing draft), and both `_add_or_update_stacked_schedule_block` and `_activate_schedule_result_as_primary` reject all non-solution and `DRAFT`-prefixed failed statuses while keeping valid restored/imported schedules allowed. Follows `docs/INVARIANTS.md`.
- **Verification:** Red proof via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_schedule_consistency.py tests/test_draft_and_master_ui.py`, then Stage 1 via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/ui/draft_sandbox_tab.py src/schedule_manager.py tests/test_schedule_consistency.py tests/test_draft_and_master_ui.py`.

#### Task 3: Fix Prior-Cycle Fleet Reconstruction, Roll-Forward Context, and Sidebar Draft Freeze
- **Model:** Gemini 4 Neon (Medium) — cross-cycle fatigue guardrail and mid-cycle freeze state contract across `state_persistence.py` and `sidebar.py`.
- **Files:** `docs/specs/schedule-consistency.md` *(edit — R-2 scenarios)*, `src/state_persistence.py` *(edit — historical fleet rebuild & roll-forward)*, `src/ui/sidebar.py` *(edit — freeze lock source fix)*, `tests/test_solver_consistency.py` *(edit — grounded-van history & freeze tests)*
- **Closes:** F-05, F-10
- **Serves:** A2
- **Outcome & Guardrails:** Rebuild outgoing Primary blocks from historical active vehicles in `prev_grid_tuples` (keeping 6-day streaks and Stage 3B memory when a van is grounded), omit same-cycle `prev_meta` on roll-forward, and retain `base_for_draft` in Sidebar Draft solves whenever `freeze_before_day_idx > 0`. Follows `docs/INVARIANTS.md`.
- **Verification:** Red proof via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_solver_consistency.py`, then Stage 1 via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/state_persistence.py src/ui/sidebar.py tests/test_solver_consistency.py`, followed by Chat 1A Stage 2 (`run_checks.py --full-suite --security --format-check` + `_evidence.py check` + `spec_check.py`).
- **Handoff:** Chat 1A commits pass Stage 2, `_evidence.py check`, and `spec_check.py` with `docs/HANDOFF.md` updated and committed.

### Chat 1B: Zero-Migration Flag Persistence, Fail-Closed Gate & `D-013c` Policy Parity

**Model:** Gemini 4 Neon (Medium) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. If it exits non-zero, stop and report its output.
Execute Wave 1 / Chat 1B (Tasks 4–5) from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run Red proof (`--expect-red`) then Stage 1 and commit each concern atomically. At handoff, run Stage 2 (`--full-suite --security --format-check`) and `_evidence.py check` (trigger: shared feature-gate, RBAC/rollback & persisted config contract across all 6 entry points). Record results in @docs/HANDOFF.md and commit.
```

#### Task 4: Persist `enable_schedule_consistency` in Metadata Row `id=5` and Enforce Fail-Closed Unset Gate
- **Model:** Gemini 4 Neon (Medium) — shared feature-flag persistence, zero-migration `id=5` contract, and fail-closed rollback gate across `models.py`, `state_persistence.py`, `solver.py`, and `schedule_manager.py`.
- **Files:** `docs/specs/schedule-consistency.md` *(edit — R-3 persistence & rollback)*, `src/models.py` *(edit — fail-closed env helper)*, `src/state_persistence.py` *(edit — persist/hydrate flag in id=5)*, `src/solver.py` *(edit — hydrate & enforce live env gate)*, `src/schedule_manager.py` *(edit — refresh flag into session config)*, `tests/test_schedule_consistency.py` *(edit — env unset/false/true tests)*, `tests/test_solver_consistency.py` *(edit — DB reload & 6-site rollback tests)*
- **Closes:** F-04, F-23
- **Serves:** A3
- **Outcome & Guardrails:** Persist the preference in `ActiveScheduleMetadataORM(id=5)` on all six paths. Unset and false must disable only consistency. Allow explicit read-only manager comparisons. Enable the feature inside positive tests and prove real execution. Follow `docs/INVARIANTS.md`.
- **Verification:** Red proof via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_schedule_consistency.py tests/test_solver_consistency.py`, then Stage 1 via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/models.py src/state_persistence.py src/solver.py src/schedule_manager.py tests/test_schedule_consistency.py tests/test_solver_consistency.py` (high-risk rollback/persistence contract — requires Stage 2 at Chat 1B handoff).

#### Task 5: Distinguish Intentional `ranking_policy.enabled=False` (`D-013c`) From Missing/Corrupt Rankings
- **Model:** Gemini 4 Neon (Medium) — cross-layer ranking loader contract across all 6 production solver trigger paths while maintaining exact 6-site AST parity and fail-closed DB error handling.
- **Files:** `docs/specs/schedule-consistency.md` *(edit — R-3 policy-OFF scenarios)*, `src/schedule_manager.py` *(edit — typed ranking load result)*, `src/state_persistence.py` *(edit — honor explicit policy-OFF)*, `src/ui/control_panel_tab.py` *(edit — propagate policy-OFF vs error)*, `src/ui/draft_sandbox_tab.py` *(edit — propagate policy-OFF vs error)*, `src/ui/sidebar.py` *(edit — propagate policy-OFF vs error)*, `tests/test_solver_consistency.py` *(edit — policy-OFF vs DB-error tests)*
- **Closes:** F-09
- **Serves:** A3
- **Outcome & Guardrails:** Ranking loaders distinguish explicit `ranking_policy.enabled=False` (resolving cleanly to Legacy Fair-Share consistency per `D-013c`) from DB/read errors or missing/corrupt snapshots (which continue to fail closed as `RANKING_UNAVAILABLE`/`RANKING_INCOMPLETE`/`RANKING_INVALID`). Follows `docs/INVARIANTS.md`.
- **Verification:** Red proof via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_solver_consistency.py`, then Stage 1 via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/schedule_manager.py src/state_persistence.py src/ui/control_panel_tab.py src/ui/draft_sandbox_tab.py src/ui/sidebar.py tests/test_solver_consistency.py`, followed by Chat 1B Stage 2 (`run_checks.py --full-suite --security --format-check` + `_evidence.py check` + `spec_check.py`).
- **Handoff:** Chat 1B complete with Stage 2, `_evidence.py check`, and `spec_check.py` passing. `docs/HANDOFF.md` updated and committed.

### Chat 1C: Voluntary pickup of one open seat

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. If it exits non-zero, stop and report its output.
Execute Wave 1 / Chat 1C (Task 6) from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Prove regressions with --expect-red, then run Stage 1 per concern and commit atomically. Run fresh Stage 2 (--full-suite --security --format-check), _evidence.py check and spec_check.py at handoff for the approval and schedule mutation boundary. Record results in @docs/HANDOFF.md and commit.
```

#### Task 6: Verify the Voluntary Pickup Exception
- **Model:** Gemini 4 Neon (High) — user consent, manager authority and stale-request checks span active and stacked schedules.
- **Files:** `docs/specs/schedule-consistency.md` *(R-8)*, `src/swap_routes.py` *(review and repair pickup submission, approval and application only if needed)*, `src/guardrails.py` *(reuse eligibility and streak checks)*, `src/ui/swap_portal_tab.py` *(existing request and approval path)*, `tests/test_swap_routes.py`, `tests/test_guardrails.py`, `tests/test_swap_portal_ui.py` *(request, approval and safety tests)*
- **Closes:** Owner clarification on voluntary pickup, after Tasks 1–5.
- **Serves:** A9
- **Outcome & Guardrails:** Verify the existing open-shift flow. Bind a voluntary request to one seat, recheck it on manager approval and preserve the driver’s future rules. Protect roles, safety, PTO and conflicts under `docs/INVARIANTS.md`.
- **Verification:** Prove single application, cancellation, denial, pending requests and re-solve handling. No standing waiver, private rank disclosure or new request workflow. Test a normal Saturday off with and without a voluntary request and a manager approval, then wrong driver, stale seat, no qualification, PTO, shift conflict and a seventh consecutive day. Verify the original profile, next week and database after failure. For a reproduced gap use `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_swap_routes.py tests/test_guardrails.py tests/test_swap_portal_ui.py`. If already correct, commit only genuine additional coverage and document the passing control. Run Stage 1 with `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/swap_routes.py src/guardrails.py src/ui/swap_portal_tab.py tests/test_swap_routes.py tests/test_guardrails.py tests/test_swap_portal_ui.py` on the affected files. Stage 2 is required for this approval boundary.
- **Handoff:** Verify Stage 2, spec, evidence and receipts on the integrated branch. Commit the Wave 1 handoff before Wave 2.

## Wave 2: Solver policy, protection, timing and evidence (Sequential — 3 chats)

### Chat 2A: Eligibility, validated allocations and weekend rest

**Model:** Gemini 4 Carbon (Medium) — multi-stage CP-SAT lexicographic constraints, ranking-fallback proofs, and budget-partitioning math require Carbon over Neon *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. If it exits non-zero, stop and report its output.
Execute Wave 2 / Chat 2A (Tasks 7–9) from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run Red proof (`--expect-red`) then Stage 1 and commit each concern atomically. At handoff, run Stage 2 (`--full-suite --security --format-check`) and `_evidence.py check` (trigger: critical CP-SAT solver coverage, ranking, and allocation contracts). Record results in @docs/HANDOFF.md and commit.
```

#### Task 7: Apply Recorded Requirements Before Any Coverage Choice
- **Model:** Gemini 4 Carbon (Medium) — shared CP-SAT feasibility constraints, block-start counting and boundary conditions require Carbon over Neon.
- **Files:** `docs/specs/schedule-consistency.md` *(R-7)*, `src/models.py` *(inspect field definitions)*, `src/solver.py` *(ordinary and fill-in paths)*, `src/solver_consistency.py` *(network and vehicle models)*, `src/schedule_consistency.py` *(independent grid checks)*, `src/mid_cycle_freeze.py` *(immutable prior work context if needed)*, `tests/test_solver.py`, `tests/test_solver_consistency.py`, `tests/test_schedule_consistency.py`, `tests/test_mid_cycle_freeze.py` *(behavior and boundary proofs)*
- **Closes:** Owner correction to the coverage rule, supporting F-06, F-21 and F-24. Requires Wave 1.
- **Serves:** A8, A5
- **Outcome & Guardrails:** Apply the same driver constraints before coverage in ordinary, staged and fill-in solves. Use real dates and at most one new block per scheduling week. A carry-in is a continuation. Report infeasible targets privately. Follow `docs/INVARIANTS.md`.
- **Verification:** Keep historical scheduled patterns separate from worked-day fatigue. Neither a voluntary exception nor a frozen conflict authorizes another. Keep the two consistency modules free of database and Streamlit calls. Prove a Saturday vacancy stays open if no eligible driver exists, a valid fill-in can cover it and a mandatory block can produce fewer shifts than requested. Test Friday–Monday twice including the boundary between cycles, a shifted calendar start, PTO between segments, a frozen start, two separated pairs, a lone shift and zero shifts. Test both modes and the disabled switch. Red proof via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_solver.py tests/test_solver_consistency.py tests/test_schedule_consistency.py tests/test_mid_cycle_freeze.py`. Stage 1 via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/solver.py src/solver_consistency.py src/schedule_consistency.py src/mid_cycle_freeze.py tests/test_solver.py tests/test_solver_consistency.py tests/test_schedule_consistency.py tests/test_mid_cycle_freeze.py`. Include all actual edits. Stage 2 at Chat 2A handoff for shared solver behavior.

#### Task 8: Protect the Compliant Allocation and Reject Unranked Fallback
- **Model:** Gemini 4 Carbon (Medium) — delicate multi-stage CP-SAT lexicographic ranking verification and Amendment #2/#3 contract requiring Carbon over Neon.
- **Files:** `docs/specs/schedule-consistency.md` *(edit — R-4 scenarios)*, `src/solver.py` *(edit — Stage 3 completion telemetry)*, `src/solver_consistency.py` *(edit — lock parity & verified fallback)*, `src/schedule_consistency.py` *(edit — baseline rank verification gate)*, `tests/test_solver_consistency.py` *(edit — Fill-In bypass & dual-fail tests)*
- **Closes:** F-21, F-22
- **Serves:** A4, A8
- **Outcome & Guardrails:** Lock a verified compliant reference after final coverage and ranking. Reject unranked locks and fallbacks. Carry Stage 3 completion from `_solve_rank_priority_lexicographic` and abort without writes if neither result is valid. Follow `docs/INVARIANTS.md`.
- **Verification:** Verify the actual final grid after fill-ins. Prohibit provisional count drift and unranked overrides of a valid Stage 3A result. Red proof via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_solver_consistency.py`, then Stage 1 via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/solver.py src/solver_consistency.py src/schedule_consistency.py tests/test_solver_consistency.py` (high-risk solver protection contract — requires Stage 2 at Chat 2A handoff). Add matched ten-versus-nine seats and equal-coverage rank tests, plus a legacy reference that violates a requirement. Check coverage after fill-ins and require a useful explanation for changes from the older scheduler.

#### Task 9: Fix Frozen-Week Weekend Slack, Per-Driver Weekend Non-Regression, and Tier 2 Spillover Audit
- **Model:** Gemini 4 Carbon (Medium) — CP-SAT freeze-boundary weekend slack constraints and `D-013a` Tier 2 spillover ranking invariants require Carbon over Neon.
- **Files:** `docs/specs/schedule-consistency.md` *(edit — R-5 weekend & spillover scenarios)*, `src/solver_consistency.py` *(edit — frozen-week & per-driver slack)*, `src/schedule_consistency.py` *(edit — per-driver wknd & Tier 2 audit)*, `tests/test_schedule_consistency.py` *(edit — spillover & per-driver wknd tests)*, `tests/test_solver_consistency.py` *(edit — frozen-W1 weekend solve test)*
- **Closes:** F-06, F-11, F-24
- **Serves:** A5, A8
- **Outcome & Guardrails:** Count frozen weekends once. Protect configured rest before coverage for each driver and the fleet. Audit Tier 2 spillover against eligible alternatives satisfying required blocks, keeping the D-013a tier order at equal coverage. Follow `docs/INVARIANTS.md`.
- **Verification:** Report historical shortfalls separately. Never transfer a shortfall between people or consume it a second time in Week 2. Red proof via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_schedule_consistency.py tests/test_solver_consistency.py`, then Stage 1 via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/solver_consistency.py src/schedule_consistency.py tests/test_schedule_consistency.py tests/test_solver_consistency.py`.
- **Handoff:** Chat 2A requires fresh Stage 2, `_evidence.py check`, scoped receipts, spec check and a committed handoff.

### Chat 2B: Time limits and shift consistency before vehicles

**Model:** Gemini 4 Carbon (Medium) — multi-stage CP-SAT budget and objective priority require Carbon over Neon *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. If it exits non-zero, stop and report its output.
Execute Wave 2 / Chat 2B (Tasks 10–11) from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Prove regressions with --expect-red, then run Stage 1 per concern and commit atomically. Run fresh Stage 2 (--full-suite --security --format-check), _evidence.py check and spec_check.py at handoff for shared solver budgeting and shift objectives. Record results in @docs/HANDOFF.md and commit.
```

#### Task 10: Fix `strict_shift_type=False` Stage 1 Bounds and Enforce Strict Budget & Live-Shadow Parity
- **Model:** Gemini 4 Carbon (Medium) — CP-SAT stage-bound feasibility under flexible shifts and strict wall-clock budget partitioning between live and shadow solvers require Carbon over Neon.
- **Files:** `docs/specs/schedule-consistency.md` *(edit — R-5 shift & budget scenarios)*, `src/solver.py` *(edit — Pass 2 reserve & shadow budget)*, `src/solver_consistency.py` *(edit — Stage 1 bounds & strict budget)*, `tests/test_solver_consistency.py` *(edit — flexible-shift & budget tests)*
- **Closes:** F-07, F-08
- **Serves:** A5
- **Outcome & Guardrails:** Stage 1 avoids intersecting per-shift bounds with `s1_s_val` when `strict_shift_type=False` or non-optimal, Pass 2 reserves fill-in time inside baseline solves when open seats and fill-ins exist, and live and shadow solves share identical baseline budgeting within `config.time_limit_seconds`. Follows `docs/INVARIANTS.md`.
- **Verification:** Red proof via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_solver_consistency.py`, then Stage 1 via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/solver.py src/solver_consistency.py tests/test_solver_consistency.py`, followed at handoff by Chat 2B Stage 2 (`run_checks.py --full-suite --security --format-check` + `_evidence.py check` + `spec_check.py`).

#### Task 11: Favor Stable Workdays and Shift Windows Over Vehicle Preferences
- **Model:** Gemini 4 Carbon (Medium) — nested CP-SAT objectives and vehicle feasibility require Carbon over Neon.
- **Files:** `docs/specs/schedule-consistency.md` *(R-9)*, `src/solver_consistency.py` *(Stage 3B and 3C)*, `src/schedule_consistency.py` *(day and shift validation)*, `src/solver.py` *(paired baseline and diagnostics if needed)*, `tests/test_solver_consistency.py`, `tests/test_schedule_consistency.py` *(tie and conflict fixtures)*
- **Closes:** Owner shift-versus-vehicle priority and F-25 evidence. Requires Task 10.
- **Serves:** A10
- **Outcome & Guardrails:** Protect the best feasible day and shift-window score before preferring any van. Preserve qualifications, locked work, time, ranking and counts. Leave `weight_vehicle_consistency` unchanged. Follow `docs/INVARIANTS.md`.
- **Verification:** Use a Tuesday morning conflict with the preferred van, a flexible-shift same-day AM versus PM conflict, a true tie and an unqualified alternative. Recompute results from both grids. Use `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_solver_consistency.py tests/test_schedule_consistency.py` for actual gaps, then `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/solver.py src/solver_consistency.py src/schedule_consistency.py tests/test_solver_consistency.py tests/test_schedule_consistency.py`. Where current behavior passes, retain the passing control without manufacturing a failure. Stage 2 at Chat 2B handoff for solver priority.
- **Handoff:** Verify Stage 2, spec, evidence and receipts and commit the Chat 2B handoff.

### Chat 2C: Shadow UI Hardening, Deterministic Test Integrity & Accelerated Replay Proof

**Model:** Gemini 4 Neon (Medium) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. If it exits non-zero, stop and report its output.
Execute Wave 2 / Chat 2C (Tasks 12–13) from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run Red proof (`--expect-red`) then Stage 1 and commit each concern atomically. At handoff, run fresh Stage 2 (`--full-suite --security --format-check`), `_evidence.py check`, `spec_check.py --roadmap docs/ROADMAP.md --base main`, and local accelerated replay checks on safe synthetic/reconstructed fixtures. Record exact metrics and any secondary-KPI exceptions in @docs/HANDOFF.md and commit.
```

#### Task 12: Surface Shadow Comparison Aborts Clearly and Invalidate Stale Draft Results
- **Model:** Gemini 4 Hydrogen (High) — spec-driven Streamlit Draft Sandbox UI extension following existing `_compute_schedule_revision_token` and RBAC widget patterns.
- **Files:** `docs/specs/schedule-consistency.md` *(edit — R-6 shadow UI scenarios)*, `src/ui/draft_sandbox_tab.py` *(edit — abort banner & revision token)*, `tests/test_draft_and_master_ui.py` *(edit — abort UI & stale-cache tests)*
- **Closes:** F-12
- **Serves:** A6
- **Outcome & Guardrails:** Shadow UI checks `is_solution_status(bundle.proposed_result.status)` to display `st.error` with `protection_violations` instead of misleading open-seat deltas, clears cached shadow results when `_compute_schedule_revision_token(draft_res)` changes, and exposes zero publish/save controls. Follows `docs/INVARIANTS.md`.
- **Verification:** Red proof via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_draft_and_master_ui.py`, then Stage 1 via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/ui/draft_sandbox_tab.py tests/test_draft_and_master_ui.py`.

#### Task 13: Fix Deterministic Solver Tests, Explicit Non-Fallback Proof, and Accelerated Local Replay
- **Model:** Gemini 4 Neon (Medium) — deterministic CP-SAT seeding (`tests/GEMINI.md`), T01–T21 test-integrity hardening, and fresh reconciliation of 8-week/12-week local replay metrics.
- **Files:** `docs/specs/schedule-consistency.md` *(edit — R-6 test-integrity scenarios)*, `src/solver.py` *(edit — optional deterministic random_seed)*, `tests/test_solver_consistency.py` *(edit — deterministic seeds & non-fallback asserts)*, `tests/test_schedule_consistency.py` *(edit — 11-transition & Pass 2 error tests)*
- **Closes:** F-01, F-13, F-25
- **Serves:** A7, A8, A9, A10
- **Outcome & Guardrails:** Verify deterministic comparisons, actual Stage 3B acceptance and deliberate fallback detection. Recompute 7 steady and 11 disrupted transitions over 8 and 12 weeks from raw grids. Separate policy impact from consistency impact. Follow `docs/INVARIANTS.md`.
- **Verification:** Use deterministic fixtures, a verified paired baseline and deterministic time and seed where applicable. Cover T15 call-outs, T03-15s/T16 date and shift checks, Pass 2 errors, approved pickups, wraparound and both flag and ranking states. Red proof via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_solver_consistency.py`, then Stage 1 via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/solver.py tests/test_solver_consistency.py tests/test_schedule_consistency.py`, followed by fresh Stage 2 across all branch-changed `.py` files + `_evidence.py check` + `spec_check.py --roadmap docs/ROADMAP.md --base main`.
- **Handoff:** All Wave 1–2 commits pass fresh Stage 2 (`0 failed`), `_evidence.py check`, `_receipt.py check --scoped`, and `spec_check.py`. Reconciled local 8-week/12-week replay metrics (with any consecutive-day/preferred-van exceptions explicitly flagged for owner decision) recorded in `docs/HANDOFF.md` and committed.

## Wave 3: Independent Verification Gate, Rollback Proof & Preview Readiness (Sequential — 1 chat)

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. If it exits non-zero, stop and report its output.
Run read-only adversarial-code-review on commits main..HEAD using only @docs/ROADMAP.md and @docs/INVARIANTS.md, taking the first-pass diff from `blind_diff.py main`. Run Stage 2 yourself without `--reuse-stage2`, confirm `_evidence.py check` and `spec_check.py --roadmap docs/ROADMAP.md --base main`, verify rollback (`SCHEDULE_CONSISTENCY_ENABLED=false` and unset), and end with Ship/Block.
```

#### Task 14: Targeted Independent Adversarial Re-Review, Fresh Stage 2 & Rollback Verification `[isolated]`
- **Model:** Gemini 4 Neon (High) — mandatory read-only final review tier (`rank >= Neon (High)`) auditing all `F-01`–`F-13` and `F-21`–`F-25` repairs, Stage 2 evidence, and instant rollback safety.
- **Files:** `docs/ROADMAP.md` *(read — acceptance & spec map)*, `docs/INVARIANTS.md` *(read — project invariants)*, `docs/specs/schedule-consistency.md` *(read — EARS requirements)*
- **Closes:** F-01, F-25
- **Serves:** A1, A2, A3, A4, A5, A6, A7, A8, A9, A10
- **Outcome & Guardrails:** Independently verify all Blocking and High repairs, A1–A10, shared driver rules with consistency off, pickup consent, shift priority and rollback. Require fresh Stage 2, evidence and spec checks. Follow `docs/INVARIANTS.md`.
- **Verification:** Run `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check` on all branch-changed `.py` files (no `--reuse-stage2`), `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`, `python -B "$HOME/repos/agy-config/dev-kit/skills/micro-task-planner/scripts/spec_check.py" --roadmap docs/ROADMAP.md --base main`, and `git diff --exit-code src/ui/interactive_board/frontend/build/`. Emit Ship/Block verdict (stop before merge/deploy/activation).
- **Handoff:** Save an independent advisory Ship or Block report outside the working tree. Include evidence for A1–A10, all unverified checks and the effect of a disabled merge on ordinary scheduling. Stop before owner sign-off or release.

## Wave Execution & Fresh-Chat Map

| Wave / Chat | Tasks | Mode | Gemini Model | Handoff Boundary |
|---|---|---|---|---|
| Wave 1 / Chat 1A | Tasks 1–3 | sequential chat | Gemini 4 Neon (Medium) | Stage 2 (`--full-suite --security --format-check` + `_evidence.py check` + `spec_check.py` for live DB transaction safety & cross-cycle fatigue integrity) |
| Wave 1 / Chat 1B | Tasks 4–5 | sequential chat | Gemini 4 Neon (Medium) | Stage 2 (`--full-suite --security --format-check` + `_evidence.py check` + `spec_check.py` for zero-migration feature persistence, fail-closed kill switch & `D-013c` policy parity) |
| Wave 1 / Chat 1C | Task 6 | sequential chat | Gemini 4 Neon (High) | Stage 2 for voluntary pickup and approval, evidence and spec checks |
| Wave 2 / Chat 2A | Tasks 7–9 | sequential chat | Gemini 4 Carbon (Medium) | Stage 2 (`--full-suite --security --format-check` + `_evidence.py check` + `spec_check.py` for CP-SAT coverage, ranking, weekend-rest & strict time-budget contracts) |
| Wave 2 / Chat 2B | Tasks 10–11 | sequential chat | Gemini 4 Carbon (Medium) | Stage 2 for timing and protected shift objectives, evidence and spec checks |
| Wave 2 / Chat 2C | Tasks 12–13 | sequential chat | Gemini 4 Neon (Medium) | Stage 2 (`--full-suite --security --format-check` + `_evidence.py check` + `spec_check.py` for milestone remediation completion & deterministic test suite) |
| Wave 3 | Task 14 | isolated chat | Gemini 4 Neon (High) | Stage 2 (fresh run without `--reuse-stage2` + `_evidence.py check` + `spec_check.py` for final read-only `adversarial-code-review`) |

---

## Owner review after Wave 3

1. Present the independent verdict and quantify changes to ordinary scheduling when consistency is disabled. Require separate owner authorization for every production-facing step. No preview, merge or activation is authorized by this plan.
2. In a later authorized isolated preview, use only a sanitized snapshot of the upcoming roster and two earlier published cycles. No writes to production. Compare the original behavior, corrected ordinary allocation and consistency results on matched inputs.
   - Run `run_consistency_shadow_comparison` and an isolated ordinary `solve_schedule(..., enable_schedule_consistency=True)` check at both `6s` and `15s`.
   - From raw assignments, check every driver requirement, wraparound, fatigue, pickup consent and per-driver weekend rest. Measure old-to-corrected differences separately. Compare consistency against the compliant reference for exact counts, final openings by date/shift/crew, ranking, actual execution and time. Report retention, coaching days and vehicle changes.
3. Before any activation, obtain explicit owner decisions on unresolved exceptions, verify isolated PostgreSQL preview tests and browser behavior, and prove false and unset disable consistency without relaxing driver rules. Scheduling policy changes require review even with the switch off.

## Optional Cleanup (Non-Blocking — Deferred)

Keep unrelated cleanup separate. If a listed issue directly defeats a mandatory check, report the dependency and address only the required part in the owning task.
- **`F-14` (Medium):** Fix shadow comparison scorecard formulas in `src/schedule_consistency.py:1735-1895` (`ref_w2` vs. 2-cycle normal pattern, per-schedule baseline/proposed denominators, `(len(ranks)-1)//2` rank-half median). *(May optionally fold into Task 12 if desired.)*
- **`F-15` (Medium):** Normalize `drv.shift_type` via `normalize_raw_shift(...)` in `_solve_stage_3c2_joint_polish` (`src/solver_consistency.py:1171`) and `_solve_existing_pipeline` (`src/solver.py:1545`).
- **`F-16` (Medium):** Align `_check_hard_schedule_guardrails` (`src/schedule_consistency.py:1359-1367`) Legacy Fair-Share weekly ceiling check with `max(drv.max_wkly, locked_w, eff_target_w)`.
- **`F-17` (Medium):** Record `stage1_optimal_out = (status1 == cp_model.OPTIMAL or best_unfilled == 0)` in `src/solver.py:121-131`.
- **`F-18` (Medium):** Reject `bool` for `final_shift_rank` and check `base_max_wkly` drift in `validate_ranking_inputs_for_consistency` (`src/schedule_consistency.py:415-452`).
- **`F-19` (Nit):** Remove unused `veh_by_id` dict in `_check_hard_schedule_guardrails` (`src/schedule_consistency.py:1244, 1370`).
- **`F-20` (Nit):** Check that the active roadmap and handoff describe this milestone after setup. Defer unrelated objective refactoring.
