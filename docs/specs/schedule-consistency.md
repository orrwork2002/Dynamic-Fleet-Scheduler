# Week-to-Week Scheduling Consistency (`D-016`)

## Purpose

Automatic scheduling must honor each driver’s recorded work requirements before comparing coverage. Among compliant schedules, maximize final seats filled, then apply the selected allocation policy. When optimizing consistency, keep workdays and shift times stable before considering the van. A driver may request an exception for one open shift through the existing approval process.

## Requirements

### R-SCHEDULE-CONSISTENCY-1: Atomic Fail-Closed Live Persistence and Publish Guards

WHEN any live re-solve, draft creation solve, stacked block solve, or primary activation encounters a non-solution status (`INFEASIBLE`, `TIMEOUT`, `MODEL_INVALID`, `UNKNOWN`, `RANKING_UNAVAILABLE`, `RANKING_INCOMPLETE`, `RANKING_INVALID`, `CONSISTENCY_ABORTED`, or `DRAFT`-prefixed equivalents), the system MUST abort without mutating live cycle dates, fleet groundings, driver profiles, assignments, primary metadata, stacked blocks, or existing drafts, and MUST display an explicit error instead of a success banner.

#### Scenario: Failed live re-solve leaves live DB untouched
- **GIVEN** a live Primary Active schedule for Cycle `C2` (`2026-11-08`) stored in PostgreSQL
- **WHEN** a Dispatch Manager triggers a live re-solve rolling forward to Cycle `C3` (`2026-11-22`) with fleet or roster edits and the solver returns `RANKING_UNAVAILABLE` or `INFEASIBLE`
- **THEN** `CycleDateConfigORM`, `VehicleSpecORM`, `DriverProfileORM`, `AssignmentRecordORM`, and `ActiveScheduleMetadataORM(id=1)` remain byte-identical to their pre-solve state and the UI displays an error notice instead of a success banner.

#### Scenario: Failed draft creation and unverified status promotion are blocked
- **GIVEN** an existing valid Draft Sandbox schedule
- **WHEN** immediate draft creation returns a non-solution status or a caller attempts to stack or activate a `DRAFT — RANKING_UNAVAILABLE` or `UNKNOWN` schedule
- **THEN** the existing Draft Sandbox is preserved unmodified and both `_add_or_update_stacked_schedule_block` and `_activate_schedule_result_as_primary` reject the schedule with `ValueError`.

### R-SCHEDULE-CONSISTENCY-2: Accurate Prior-Cycle History and Mid-Cycle Lock Sources

WHEN constructing historical reference blocks on live roll-forward or mid-cycle Draft re-solves, the system MUST reconstruct prior-cycle schedules using their historical active fleet (preserving assignments on vehicles grounded or removed in the target cycle), MUST NOT pass prior-cycle metadata as same-cycle `previous_result`, and MUST preserve `base_for_draft` as the freeze lock source whenever `freeze_before_day_idx > 0`.

#### Scenario: Grounding a vehicle for the upcoming cycle preserves prior-cycle fatigue and consistency history
- **GIVEN** a live Primary cycle `C2` where Van `101` was active and drivers worked trailing consecutive days on Van `101`
- **WHEN** a manager grounds Van `101` for Cycle `C3` and triggers a live re-solve
- **THEN** the reconstructed `C2` reference block retains all worked shifts on Van `101` for both 6-day consecutive fatigue enforcement and Stage 3B weekday affinity, and `build_weekday_affinity_profile` does not treat `C2` as same-cycle preservation for `C3`.

#### Scenario: Sidebar Draft solve with mid-cycle freeze and `preserve_existing=False`
- **GIVEN** a Draft Sandbox schedule with `freeze_before_day_idx > 0`
- **WHEN** a manager solves to Draft from the Sidebar with `preserve_existing_schedule=False`
- **THEN** `FleetScheduleSolver` receives `base_for_draft` as `previous_result` rather than falling back to `st.session_state.schedule_result`.

### R-SCHEDULE-CONSISTENCY-3: Zero-Migration Persistence, Fail-Closed Feature Gate, and `D-013c` Policy-OFF Parity

The system SHALL persist `SolverConfig.enable_schedule_consistency` across all six solver entry points without schema migrations, SHALL enforce a fail-closed runtime gate where unset or falsy `SCHEDULE_CONSISTENCY_ENABLED` bypasses live consistency execution (permitting only explicit Manager `shadow_evaluation=True` runs), and SHALL distinguish intentional `ranking_policy.enabled=False` (`D-013c`) from missing or corrupt ranking snapshots.

#### Scenario: Setting survives DB reload while unset env fails closed
- **GIVEN** `enable_schedule_consistency=True` saved via `_persist_and_sync_state_async`
- **WHEN** configuration is reloaded via `load_persistent_app_state` or `FleetScheduleSolver.from_db_session` with `SCHEDULE_CONSISTENCY_ENABLED=true` vs. unset/`false`
- **THEN** the saved preference persists cleanly across reloads and all six entry points when enabled, while both `SCHEDULE_CONSISTENCY_ENABLED=false` and unset `SCHEDULE_CONSISTENCY_ENABLED` bypass Stage 3B on live routes.

#### Scenario: Intentional Ranking Policy OFF runs Legacy Fair-Share while DB failure fails closed
- **GIVEN** `SolverConfig.use_rank_priority_mode=True` and `enable_schedule_consistency=True`
- **WHEN** `ranking_policy.enabled=False` in the database versus when ranking loading fails or omits an active regular driver while `ranking_policy.enabled=True`
- **THEN** intentional `policy.enabled=False` solves cleanly in Legacy Fair-Share consistency mode, whereas DB errors or incomplete snapshots fail closed with `RANKING_UNAVAILABLE` or `RANKING_INCOMPLETE`.

### R-SCHEDULE-CONSISTENCY-4: Unbypassable Allocation Parity and Verified Ranking Fallback

WHEN a consistency solve compares allocations, both plans MUST obey the same driver requirements and use the same inputs. In ranked mode any reference used for locking or fallback MUST have completed ranking and passed an independent check. An early change in coverage MUST NOT waive the individual allocation check. A noncompliant historical baseline cannot supply counts, a coverage floor or a fallback. If no compliant verified result is available, abort safely without writing.

#### Scenario: Pre-Pass-2 coverage gain covered by Fill-In cannot redistribute regular shifts
- **GIVEN** a baseline with one Pass 1 vacancy covered by a qualified Fill-In (`0` final open seats) and Stage 1 covering that seat with a regular driver (`0` final open seats)
- **WHEN** `solve_hybrid_staged_consistency` executes
- **THEN** `verify_final_schedule_protection` preserves the compliant ordinary allocation because the final seats are identical. If a different choice truly covers more seats after fill-ins, evaluate it during allocation, verify ranking among equally covered valid plans and then lock the winning counts before optimizing consistency.

#### Scenario: Unranked baseline Stage 1/2 fallback is never used to overwrite Stage 3A or returned as valid
- **GIVEN** a baseline whose Stage 3 ranking stage was skipped or returned no solution (leaving Tier 2 excesses or illegitimate inversions)
- **WHEN** Stage 3A succeeds or when both baseline Stage 3 and proposed Stage 3A fail
- **THEN** the solver never locks or returns the unranked baseline as a valid `FEASIBLE` solution. If neither stage is verified ranked, it terminates with `STATUS_CONSISTENCY_ABORTED`.

### R-SCHEDULE-CONSISTENCY-5: Exact Coverage, Weekend-Rest, Tier 2 Spillover, and Strict Time-Budget Parity

The staged consistency solver SHALL account for frozen weekend work without creating any new shortfall in the configured rest minimum, preserve each driver’s and the fleet’s rest, detect Tier 2 spillover rank inversions among feasible alternatives, avoid artificial per-shift infeasibility in flexible mode and respect the same time limit in live and shadow solves.

#### Scenario: Mid-cycle freeze in Week 2 with locked Week 1 weekend slack
- **GIVEN** `freeze_before_day_idx=7` where a driver worked both Saturday and Sunday in frozen Week 1 (`locked_wknd_slack=1`)
- **WHEN** the consistency solver optimizes Week 2
- **THEN** the locked record is preserved and any existing shortfall is reported. The solver cannot spend that shortfall again in Week 2, transfer it to someone else or add a new violation in any phase.

#### Scenario: Strict wall-clock budget and live-shadow baseline parity
- **GIVEN** identical inputs solved at `6s`, `12s`, and `15s` via ordinary enabled solving and `run_consistency_shadow_comparison`
- **WHEN** both paths execute
- **THEN** both use identical baseline budget allocation, reserve Pass 2 Fill-In time when open seats and fill-ins exist, and stay within `time_limit_seconds`.

### R-SCHEDULE-CONSISTENCY-6: Honest Read-Only Shadow UI and Deterministic Non-Fallback Verification

The Manager-only read-only shadow comparison UI MUST display explicit error banners on non-solution proposed statuses and invalidate cached shadow results when the Draft revision changes, and automated regression tests MUST deterministically prove Stage 3B acceptance (`fallback_triggered=False`) alongside full coverage, ranking, and rollback checks.

#### Scenario: Shadow UI surfaces ranking aborts and clears stale Draft comparisons
- **GIVEN** a Manager viewing Draft Sandbox shadow comparison
- **WHEN** `run_consistency_shadow_comparison` returns `RANKING_UNAVAILABLE` or when the manager edits Draft fleet, drivers, or PTO
- **THEN** the UI displays an explicit abort error instead of misleading open-seat deltas, clears stale shadow tables on Draft revision change, and exposes zero publish or save controls.

#### Scenario: Positive consistency tests reject silent fallback to baseline
- **GIVEN** the T01–T21 consistency test suite running with deterministic CP-SAT settings
- **WHEN** Stage 3B is forced to fail and fall back to baseline
- **THEN** every positive-path scenario test fails explicitly rather than passing on fallback output.

### R-SCHEDULE-CONSISTENCY-7: Driver requirements and coverage

Every automatic scheduling path SHALL enforce recorded availability, days off, PTO, required weekend days off and selected no-gap blocks before maximizing final coverage. This applies to regular and fill-in drivers, ranked and Fair-Share allocation, ordinary and comparison solves, all six entry points, fallbacks and both states of the consistency switch. Preserve qualification, daily limits, weekly ceilings, six-day limits, locked assignments and all existing non-waivable rules.

#### Scenario: One shift too many
- **GIVEN** a driver has Saturday off, requires consecutive days and can work Monday, Tuesday, Thursday and Friday, with Wednesday unavailable
- **WHEN** a four-shift target or a high rank would otherwise assign all four days
- **THEN** choose at most one uninterrupted block, such as Monday and Tuesday. Try other eligible drivers and qualified fill-ins for the rest. Leave unresolved seats open and report the shortfall. Never schedule Saturday, bridge the gap or force an invalid assignment to reach a minimum.

#### Scenario: A repeating Friday–Monday block crosses the boundary
- **GIVEN** a Sunday-start workweek and a driver who selects No Gaps, with no conflicting restrictions
- **WHEN** the driver works Friday and Saturday, then Sunday and Monday, and repeats this the following week
- **THEN** each Friday–Monday run is valid. Count one new contiguous block start per scheduling week at most. The continuation must connect to an actual preceding day, including across published cycles. Count each shift toward its real week. Reject two separate starts in one week, even if both segments are adjacent pairs. A single shift is one block and zero shifts is valid. Do not join unrelated dates by wrapping the displayed grid.

#### Scenario: Coverage decides first among compliant plans
- **GIVEN** all requirements are met and one feasible allocation covers ten seats after fill-ins while another covers nine but gives a higher-ranked driver one extra shift
- **WHEN** the scheduler compares them
- **THEN** select ten. If two feasible alternatives both cover ten with equivalent protected coverage, apply the existing rank and attendance rules when enabled. A higher rank never permits an invalid shift. In intentional Fair-Share mode use its allocation policy instead.

#### Scenario: A previous schedule conflicts with a requirement
- **GIVEN** older logic filled Saturday against a restriction or split a required block
- **WHEN** the corrected scheduler builds the comparison for the same inputs
- **THEN** recompute a compliant reference before enforcing allocation and coverage protection. Report the change from older behavior separately. Preserve the compliant winner’s per-driver weekly counts and final coverage during consistency and vehicle optimization. No fallback may restore a violation. A frozen conflict stays visible, unchanged and cannot authorize another violation.

### R-SCHEDULE-CONSISTENCY-8: Voluntary exceptions for one open shift

A driver MAY request an available open seat outside their usual pattern through the existing pickup process. An approved exception SHALL be limited to the requested person, shift, date and open seat. No automatic path may assume consent. Existing approval, eligibility, safety, privacy and conflict checks still apply.

#### Scenario: A driver volunteers for Saturday
- **GIVEN** the driver normally has Saturdays off and there is an open Saturday seat
- **WHEN** that driver requests this specific seat and the authorized manager approves it after validation
- **THEN** only that seat is assigned. The profile and subsequent Saturdays remain unchanged. An approved exception is preserved where the existing schedule is locked, counts toward every actual-work safety check and grants no permission for other exceptions.

#### Scenario: A request cannot waive a safety restriction
- **GIVEN** the seat is taken, the driver is unqualified, is already working that day, has approved PTO or would work a seventh consecutive day
- **WHEN** the request is processed or an old approval is retried
- **THEN** refuse the incompatible pickup on the server with no partial change. A pending, declined, cancelled or stale request never grants consent. A driver cannot self-approve.

### R-SCHEDULE-CONSISTENCY-9: Stable shifts before vehicle choice

WHEN the consistency feature optimizes a compliant allocation, stable weekdays and shift windows SHALL take priority over both repeating the same vehicle and assigning a preferred vehicle. Vehicle selection may resolve ties only after higher priorities are protected. Vehicle availability, crew requirements and qualifications remain binding.

#### Scenario: The usual van is busy
- **GIVEN** two equally covered, equally ranked, compliant assignments with identical driver totals where a different qualified van preserves Tuesday morning and the usual van would move the work to Thursday or Tuesday afternoon
- **WHEN** the consistency solver chooses between them
- **THEN** retain Tuesday morning on the different van. The vehicle pass cannot reduce the best accepted day-and-shift result. When shift outcomes tie, use the existing vehicle preferences.

#### Scenario: Report actual outcomes
- **GIVEN** a comparison on the same inputs
- **WHEN** the manager reads the results
- **THEN** report recurring weekday and shift-window matches, block violations, weekend shortfalls, open seats, individual allocation changes and vehicle metrics separately. An average satisfaction rate cannot excuse a broken requirement. A vehicle metric miss is reported and cannot displace a better shift pattern.
