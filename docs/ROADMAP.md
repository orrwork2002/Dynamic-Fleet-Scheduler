# Weighted Driver Ranking, Dynamic Reliability Bounds & Excused Attendance — Micro-Task Roadmap

Milestone: **Weighted Driver Ranking, Two-Tier Attendance Reliability Bounds with Per-Driver Hard Floors, Streamlined Excused Attendance (Board Right-Click + Daily Quick-Log) & High-Contrast Draft Comparison Cards** (source of truth: approved `implementation_plan.md`, branch `feat/driver-rankings-excused-attendance`, Draft `D-013` in `docs/DECISIONS.md`).

> Prior completed milestone (**Option 2 — Interactive Schedule Board**, Waves 1–6) is archived in [ROADMAP-interactive-board-waves-1-3.md](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/docs/archive/ROADMAP-interactive-board-waves-1-3.md) and [ROADMAP-interactive-board-waves-4-6.md](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/docs/archive/ROADMAP-interactive-board-waves-4-6.md).

## Acceptance Checks
- **A1:** Alembic migration `0004` adds the 4 normalized ranking tables (`ranking_policy_configs`, `ranking_metric_definitions`, `driver_ranking_values`, `driver_rank_overrides`) and additive columns/constraints on `driver_profiles`, `solver_configs`, `call_out_records`, and `tardiness_records`, backfills `hard_min_wkly <= min_wkly`, passes `upgrade → downgrade → upgrade` cleanly on SQLite and non-prod PG, and keeps ranking data intact across `delete(DriverProfileORM)` roster reloads — *Try:* run `run_checks.py` on `tests/test_migrations.py` and `tests/test_ranking_store.py`.
- **A2:** Pure `src/ranking_engine.py` computes hybrid weighted scores from built-in (`attendance_reliability_pct`, `on_time_pct`, `available_days_per_wk`) and custom numeric stats (`percent_0_100` vs `fleet_minmax`, higher/lower direction, zero-spread neutral `50.0`, median imputation), ranks drivers per shift (`Morning` `#1..N`, `Afternoon` `#1..M`), and parses/exports CSV safely (BOM, NaN/Inf, formula-injection escaping) — *Try:* run `run_checks.py` on `src/ranking_engine.py` and `tests/test_ranking_engine.py`.
- **A3:** Two-Tier reliability gating (`100%`/`95%`/`90%` thresholds + `min_scheduled_shifts_for_tier2` grace) leaves Tier 1 `Min/Max Wkly` untouched, linearly scales Tier 2 bounds down to per-driver `hard_min_wkly`, and applies deterministic manual rank overrides (`manual_rank` + `override_reason`) resolving pin collisions without altering Tier 2 bounds (`D-013c`) — *Try:* inspect Rankings Tab leaderboard while toggling thresholds and pinning two drivers to rank `#1`.
- **A4:** Excused absences (`excused_sick`, `excused_pto`, `excused_other`) and tardies (`excused_tardy`) persist with `is_excused`↔`incident_category` parity, exclude excused absences from both reliability penalty and `effective_scheduled` denominator, support 1-click Excused reclassification (including grid-only call-out upsert fallback), power the Daily Quick-Log roster sheet, and preserve legacy analytics keys — *Try:* log and reclassify excused vs. unexcused incidents in the Attendance tab and verify Reliability % updates immediately.
- **A5:** Rank-Prioritized CP-SAT scheduling always maximizes vehicle utilization (`-10_000_000` coverage > `-250_000` weekend rest > `-180_000` Tier 2 soft `eff_max_wkly` cap up to hard `base_max_wkly` per `D-013a`), protects `hard_min_wkly` floors first, awards surplus top-down by rank, cuts lowest ranks first under groundings (`D-013b`), favors higher ranks on contested preferred vehicles/consecutive blocks, keeps 2-crew/6-day/Fill-In intact, and preserves 100% Legacy Fair-Share parity when OFF — *Try:* run `tests/test_mid_cycle_freeze.py` and `tests/test_solver.py`, then compare Draft Sandbox solves ON vs. OFF.
- **A6:** Right-clicking or tapping `⋮` on assigned Live Master Board cells opens `attendance_quick_log_dialog` (works with Edit Mode OFF or ON, disabled while staged drag edits exist or `db_read_error` is true, supports stacked blocks with single-dialog guard), persists absence/tardy incidents with redacted open-shift broadcast emails, and is strictly absent in Driver View, Draft Sandbox, and Past Schedules — *Try:* right-click a Live Master Board cell as Manager with Edit Mode OFF, then verify zero context menu in Driver View and Past Schedules.
- **A7:** Manager-only `🏆 Driver Rankings & Priority` tab, Daily Quick-Log & 1-click Excused toggle in Attendance tab, editable `Hard Floor` + read-only `Shift Rank`/`Tier`/`Eff Min–Max` previews in Control Panel, Availability Rules, and Draft Sandbox, and Sidebar Rank-Prioritized toggle persist cleanly across DB saves, Excel imports, and reloads — *Try:* set custom Hard Floors, add a custom stat, run a Draft solve, import an Excel workbook, and confirm values persist after reload.
- **A8:** Draft vs. Previous individual driver 14-day comparison cards and table clearly distinguish solid-blue `Worked (Same)` from dashed muted-slate `OFF`, strike through `Removed` shifts, and render the compact color legend while preserving `src/schedule_diff.py` diff kinds — *Try:* inspect an individual driver comparison in Draft Sandbox with Worked, OFF, Added, Removed, Changed, and Called Out days.
- **A9:** Server-side `require_manager()` enforces allowed and denied paths for Unauthenticated, Driver, and Dispatch Manager across all ranking CRUD, excused toggles, tardiness writes, and quick-log board endpoints; Driver `CallOutRecordResponse` redacts `isExcused`/`incidentCategory` to `None`; Manager logout purges ranking session keys; `.ics` exports and open-shift emails never leak rankings or medical/excused reasons (`D-003`) — *Try:* run `tests/test_ranking_store.py`, `tests/test_role_enforcement.py`, `tests/test_auth.py`, and `tests/test_ui_auth_gate.py`.
- **A10:** Realistic non-mocked end-to-end scenarios, dual-stack Stage 2 gates (`run_checks.py --full-suite --security --format-check`, `run_ts_checks.py --full-suite --security --build --audit`, `npm run format:check`, `git diff --exit-code src/ui/interactive_board/frontend/build/`, `_evidence.py check`), and fresh read-only `adversarial-code-review` pass cleanly with zero regressions before owner sign-off — *Try:* execute `tests/test_ranking_e2e_scenarios.py` and confirm Wave 7 review verdict + `_evidence.py check`.

## Access Control & Roles Matrix
Every protected surface requires both **allowed** and **denied** automated tests per role (`AGENTS.md` §4 / `D-003`):

| Role | Ranking Policy / Metrics / Values / Overrides | Excused Attendance Toggle & Tardiness CRUD | Live Board Quick-Log Attendance (`canQuickLogAttendance`) | Call-Out Record List (`_execute_list_call_out_records`) | `🏆 Driver Rankings & Priority` Tab & Solve Ranking Inputs |
|---|---|---|---|---|---|
| **Unauthenticated** | Denied (`AuthorizationError`) | Denied (`AuthorizationError`) | Denied (`AuthorizationError`) | Denied (`AuthorizationError`) | Denied (entry passcode gate only) |
| **Driver** *(passcode + PIN)* | Denied (`AuthorizationError`) | Denied (`AuthorizationError`) | Denied (`canQuickLogAttendance=False`; events rejected) | Allowed for own PIN-verified records only (`isExcused=None`, `incidentCategory=None`) | Hidden + server-denied; zero ranking keys in session state or exports |
| **Dispatch Manager** | Allowed (`require_manager`, explicit `auth_context`) | Allowed (`require_manager`, row-locked) | Allowed on Live boards only (`not db_read_error`; `False` on Draft/Past) | Allowed for all records with full `isExcused` & `incidentCategory` | Allowed across Rankings tab, Control Panel, Draft Sandbox & live/stacked solves |

## Upfront Module Boundaries
- `src/ranking_engine.py` *(create — pure ranking math)*: Zero `streamlit`/DB imports; owns `RankingPolicyConfig`, `RankingMetricSpec`, `DriverAttendanceSummary`, `DriverRankOverride`, `DriverRankingSnapshot`, default metrics, reliability/bounds math, shift ranking + pin collision resolution, and safe CSV parsing/export.
- `src/ranking_store.py` *(create — async Manager-only ranking persistence & live DB evaluation)*: Zero `streamlit` imports; owns explicit-`auth_context` CRUD for the 4 ranking tables plus `_bg_loop`-safe `compute_live_ranking_snapshots_db()` loading DB schedule blocks and attendance directly.
- `alembic/versions/0004_driver_rankings_and_excused_attendance.py` *(create — deltas-only reversible schema migration)*: Adds 4 ranking tables (no `driver_profiles` cascade FK) and additive columns/constraints with `hard_min_wkly <= min_wkly` backfill and PG timeouts/`NOT VALID` validation.
- `src/ui/rankings_tab.py` *(create — Manager-only Rankings UI tab)*: Renders Two-Tier policy bar, weighted stats editor, driver custom-stat + Hard Floor matrix, CSV upload/download, Morning/Afternoon leaderboards, and inline Manual Rank Override editor with `require_manager()` + `db_degraded` guards.
- `src/models.py`, `src/database.py`, `src/serialization.py`, `src/state_persistence.py`, `src/schedule_manager.py`, `src/excel_importer.py`, `src/auth.py` *(edit — shared domain, persistence, import & logout seams)*: Propagate `hard_min_wkly` and `SolverConfig` rank fields cleanly across all constructors/upserts/imports, wire `_bg_loop`-safe ranking snapshots into solves, and purge ranking session keys on logout.
- `src/swap_routes.py`, `src/attendance_service.py` *(edit — excused attendance backend & analytics)*: Persist `is_excused`/`incident_category` with parity checks, redact non-Manager `CallOutRecordResponse`, provide 1-click excused updates (including grid-only call-out upsert), Daily Quick-Log listing, and denominator-excluding `attendance_summaries`.
- `src/mid_cycle_freeze.py`, `src/solver.py` *(edit — rank-prioritized target scaling & CP-SAT objective)*: Implement Phases A–D rank allocation/grounding cuts and CP-SAT hard-floor/rank-bonus/preference scaling while preserving 100% Legacy Fair-Share parity when disabled.
- `src/board_actions.py`, `src/ui/interactive_board/__init__.py`, `src/ui/board_dialogs.py`, `src/ui/master_board.py`, `src/ui/interactive_board/frontend/src/{types.ts,BoardGrid.tsx,App.tsx,styles.css}` *(edit — live board quick-log popup)*: Wire Manager-Live-only `canQuickLogAttendance`, right-click/touch `⋮` menu, `attendance_quick_log_dialog`, and committed Vite bundle (`D-011`).
- `app.py`, `src/ui/{callout_stats_tab,control_panel_tab,availability_rules_tab,draft_sandbox_tab,sidebar,components}.py` *(edit — Manager UI integration & Draft comparison clarity)*: Wire new tab, Daily Quick-Log, Hard Floor/Rank previews across all 6 solver triggers, and blue Worked vs. slate OFF comparison visuals.

## Audit Coverage & Seam Grep Summary
- **Overlooked dependencies caught before planning:**
  1. `src/state_persistence.py:1176,1274` builds manual column dicts (`cfg_vals`, `d_vals`) for `ON CONFLICT DO UPDATE` instead of `.from_domain()` — included in Task 9 so `hard_min_wkly` and `SolverConfig` rank fields are never silently dropped.
  2. `src/history_store.py:189` runs `delete(DriverProfileORM)` during full roster saves — `driver_ranking_values` and `driver_rank_overrides` MUST omit cascading FKs to `driver_profiles.name` (matching `DriverPinORM` in `D-005`) and test survival in Task 4.
  3. `src/state_persistence.py:1113` executes on `_bg_loop` where `st.session_state` is empty and `run_async()` is forbidden — `src/ranking_store.py:compute_live_ranking_snapshots_db()` reads PostgreSQL directly (no Streamlit, no nested `run_async`).
  4. `src/excel_importer.py:213,564`, `src/ui/components.py:203`, and `src/ui/draft_sandbox_tab.py:2040` construct `DriverProfile(...)` explicitly — all included (Tasks 9, 14, 17) so `hard_min_wkly` never resets to `2`.
  5. All 6 `FleetScheduleSolver` call sites (`state_persistence.py:1113`, `schedule_manager.py:640`, `control_panel_tab.py:393,418`, `sidebar.py:480`, `draft_sandbox_tab.py:2081`) wired to pass live `ranking_snapshots` when Manager solves in Rank-Prioritized mode.
  6. `src/ui/master_board.py:922` previously rendered static HTML (`component_mode=None`) when Edit Mode was OFF, and `src/ui/interactive_board/__init__.py:340` returned `None` for all `read_only` events, while `src/board_actions.py:530` set `editTarget=None` in `read_only` — resolved cleanly via explicit `allow_quick_log_attendance` / `canQuickLogAttendance` in Tasks 11–12.
  7. `src/email_service.py:898` embeds `reason_context` in broadcast emails to other drivers — quick-log and Daily Quick-Log open-shift broadcasts MUST pass redacted `"Open Shift Coverage Needed"` (zero medical/excused/driver attribution leak).
  8. `src/auth.py:605` and `src/schedule_manager.py:177` both purge manager session state on logout — both updated in Task 4.
  9. `tests/test_schedule_diff.py:452` asserts `cara_df["Change"].iloc[0] == "Unchanged"` and `tests/test_availability_and_callout_ui.py:546` mocks legacy `_compute_rolling_callout_metrics` dict keys — handled cleanly in Tasks 15 and 18.
  10. `alembic/versions/0004` adds `hard_min_wkly DEFAULT 2` to populated `driver_profiles` where Fill-In drivers have `min_wkly=0` — backfill `hard_min_wkly = MIN(hard_min_wkly, MAX(0, min_wkly))` in Task 2 avoids impossible floor > min states.
- **Policy decisions locked or active (`docs/DECISIONS.md` `D-013`):**
  - `D-013a` *(confirmed 2026-12-21)*: maximize vehicle utilization first — hard ceiling `max(base_max_wkly, locked_w)` with Tier 2 `eff_max_wkly` enforced as a `-180_000` soft cap strictly below coverage (`-10_000_000`) and weekend rest (`-250_000`) and strictly above Hard Floor (`-80_000`).
  - `D-013b` (strict waterfall surplus/cut), `D-013c` (manual override pins rank only; `policy.enabled and config.use_rank_priority_mode` precedence; `policy.enabled=True` with reclassification banner), `D-013d` (`include_future_cycle_days=False` for rankings through `get_hub_today()`).
  - Unsaved drag-and-drop edits conflict with Live Board right-click quick-log → disable context menu while `staging.edits.length > 0` (Task 10).
  - Grid-only call-outs (`id=None`) when toggling Excused → upsert/materialize DB record cleanly via natural key (Task 5).
  - Legacy `Attendance Reliability %` key compatibility vs. tardy-weighted ranking reliability → preserve existing `driver_rows` semantics while adding `Excused` columns + `attendance_summaries` (Task 6).
- **Plan-time toolchain & legacy format debt (`ruff format --check`):**
  - Already clean: `app.py`, `src/{state_persistence,schedule_manager,board_actions,auth}.py`, `src/ui/{board_dialogs,master_board,draft_sandbox_tab}.py`, `src/ui/interactive_board/__init__.py`, `tests/{test_state_persistence,test_board_actions,test_board_dialogs,test_interactive_board_component,test_interactive_master_board,test_draft_and_master_ui,test_auth}.py`.
  - Pre-existing format debt (land dedicated `style: format legacy ...` prep commit before behavioral commit in the first chat touching each file, per `AGENTS.md` §5.2): `src/{models,database,swap_routes,attendance_service,mid_cycle_freeze,solver,serialization,excel_importer}.py`, `src/ui/{callout_stats_tab,control_panel_tab,availability_rules_tab,sidebar,components}.py`, `tests/{test_migrations,test_neon_integration,test_solver,test_mid_cycle_freeze,test_swap_routes,test_persistence,test_availability_and_callout_ui,test_role_enforcement,test_serialization,test_excel_and_calendar,test_stacking_and_control_panel,test_ui_auth_gate,test_ui_caching,test_schedule_diff}.py`.
  - Biome v2 tooling note: `run_ts_checks.py --format-check` passes `--check` rejected by Biome v2; pair `npm run format:check` with `run_ts_checks.py --full-suite --security --build --audit` and `git diff --exit-code src/ui/interactive_board/frontend/build/`.
- **Unread / out-of-scope production files (audited by grep for seams, no behavioral edits needed):** `src/default_data.py`, `src/guardrails.py`, `src/gemini_swap_assistant.py`, `src/calendar_export.py` (confirmed `mask_callout_names=True`, zero ranking/excused fields), `src/excel_exporter.py` (Manager-only gated), `src/ui/swap_portal_tab.py`, `src/ui/individual_schedule.py` (reads redacted `CallOutRecordResponse` only), `src/ui/past_schedules_tab.py` (calls `_render_master_schedule_section` in default `read_only` mode), `src/ui/styles.py`.

---

## Wave 1: Feature Branch, Domain Models, ORM Schema & Alembic Migration `0004` (Sequential — 2 chats)

### Chat 1A: Branch Setup, Domain Models & Normalized ORM Schema
**Model:** Gemini 4 Neon (Medium) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Cut branch `feat/driver-rankings-excused-attendance` from `main` (if not already checked out), then execute Wave 1 / Task 1 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Land a mechanical `ruff format` prep commit on legacy unformatted files in `Files` before the behavioral commit (`AGENTS.md` §5.2). Run Stage 1 and commit each concern. Record results in @docs/HANDOFF.md and commit.
```

#### Task 1: Add Hard-Floor & Rank Fields to Domain Models and Normalized Ranking / Excused ORM Models
- **Model:** Gemini 4 Neon (Medium) — shared `DriverProfile`/`SolverConfig` contracts and normalized SQLAlchemy 2.0 ORM constraints without cascading roster FKs
- **Files:** [src/models.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/models.py) *(edit — add `hard_min_wkly` clamping and `SolverConfig` rank fields)*, [src/database.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/database.py) *(edit — add columns, `CheckConstraint`s, and 4 ranking ORM tables)*, [tests/test_persistence.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_persistence.py) *(edit — add ORM constraint, round-trip, and default tests)*
- **Serves:** A1, A3, A4
- **Outcome & Guardrails:** Prep-formats legacy files first, adds clamped `hard_min_wkly` and rank config fields in `src/models.py` plus 4 normalized ranking ORM tables (zero cascading FK to `driver_profiles.name`) and `is_excused`/`incident_category` parity constraints in `src/database.py`; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_persistence.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/models.py src/database.py tests/test_persistence.py`.
- **Handoff:** Branch `feat/driver-rankings-excused-attendance` created and ORM/domain schema extensions verified under Stage 1.

---

### Chat 1B: Alembic Migration `0004` & Reversibility Gate
**Model:** Gemini 4 Neon (High) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 1 / Task 2 from @docs/ROADMAP.md following @docs/INVARIANTS.md, @docs/HANDOFF.md, and `.agents/skills/safe-db-migration/SKILL.md`.
Land a mechanical `ruff format` prep commit on legacy unformatted test files before the behavioral commit (`AGENTS.md` §5.2). Run Stage 2 (`--full-suite --security --format-check`) and `_evidence.py check` for this database migration, record results in @docs/HANDOFF.md, and commit.
```

#### Task 2: [isolated] Author Reversible Alembic Migration `0004` With `hard_min_wkly` Backfill & Round-Trip Tests
- **Model:** Gemini 4 Neon (High) — reversible PostgreSQL/SQLite Alembic migration with online-DDL `NOT VALID` validation and populated-row backfill
- **Files:** [alembic/versions/0004_driver_rankings_and_excused_attendance.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/alembic/versions/0004_driver_rankings_and_excused_attendance.py) *(create — deltas-only `0004` migration and clean `downgrade()`)*, [tests/test_migrations.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_migrations.py) *(edit — test `0004` PG offline SQL, SQLite round-trip, and backfill)*, [tests/test_neon_integration.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_neon_integration.py) *(edit — verify ephemeral-schema `0004` round-trip when dev PG set)*
- **Serves:** A1
- **Outcome & Guardrails:** Creates deltas-only `0004` (`down_revision="0003_drop_assignment_driver_fk"`) with PG `lock_timeout='5s'`/`statement_timeout='30s'`, `NOT VALID` + `VALIDATE CONSTRAINT`, `hard_min_wkly <= min_wkly` backfill, and reversible `downgrade()`; follows `docs/INVARIANTS.md`.
- **Verification:** Stage 2 (persisted schema & Alembic migration) — Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_migrations.py`; Green Stage 2: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check src/models.py src/database.py alembic/versions/0004_driver_rankings_and_excused_attendance.py tests/test_persistence.py tests/test_migrations.py tests/test_neon_integration.py` and `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`.
- **Handoff:** Migration `0004` passes offline PG SQL, SQLite `upgrade → downgrade → upgrade`, and Python Stage 2 + `_evidence.py check`.

---

## Wave 2: Pure Ranking Engine & Manager-Only Async Ranking Store (Sequential — 1 chat)

### Chat 2A: Pure Ranking Engine, Async Ranking Store & Auth Logout Purge
**Model:** Gemini 4 Neon (High) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 2 / Tasks 3–4 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run Stage 1 and commit each concern. At handoff, run Stage 2 (`--full-suite --security --format-check`) and `_evidence.py check` for the new persisted tables, `D-003` RBAC, and logout purge seam. Record results in @docs/HANDOFF.md and commit.
```

#### Task 3: Implement Pure Python Weighted Ranking Engine & Safe CSV Parser
- **Model:** Gemini 4 Neon (Medium) — pure scoring normalization, Two-Tier linear bound scaling, and deterministic manual-override collision math
- **Files:** [src/ranking_engine.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ranking_engine.py) *(create — pure dataclasses, Two-Tier bounds, shift ranking, CSV helpers)*, [tests/test_ranking_engine.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_ranking_engine.py) *(create — unit tests for normalization, tiers, overrides, and CSV errors)*
- **Serves:** A2, A3
- **Outcome & Guardrails:** Implements zero-Streamlit `src/ranking_engine.py` with excused-denominator reliability, grace period, anchored Tier 2 scaling to `hard_min_wkly`, hybrid normalization (`50.0` zero-spread, median imputation), collision-safe shift overrides, and safe CSV I/O; follows `docs/INVARIANTS.md`.
- **Verification:** Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/ranking_engine.py tests/test_ranking_engine.py`.

#### Task 4: Implement Async Manager-Only Ranking Store & Logout Session Purge
- **Model:** Gemini 4 Neon (High) — `D-003` server-side RBAC, roster-reload durability, `_bg_loop`-safe DB snapshot query, and auth logout purge
- **Files:** [src/ranking_store.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ranking_store.py) *(create — explicit-auth async CRUD and DB-backed snapshot evaluator)*, [src/auth.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/auth.py) *(edit — purge manager ranking keys in `logout_manager`)*, [src/schedule_manager.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/schedule_manager.py) *(edit — purge ranking keys in `_clear_manager_only_session_state`)*, [tests/test_ranking_store.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_ranking_store.py) *(create — RBAC allowed/denied, default seeding, and roster-reload survival tests)*, [tests/test_auth.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_auth.py) *(edit — test logout purge of ranking session keys)*
- **Serves:** A1, A3, A9
- **Outcome & Guardrails:** Adds zero-Streamlit `src/ranking_store.py` enforcing fail-closed `require_manager()` across all CRUD and default metric seeding (built-ins undeletable), proves survival across `delete(DriverProfileORM)`, and purges ranking session keys on logout; follows `docs/INVARIANTS.md`.
- **Verification:** Stage 2 (new persisted ranking tables, `D-003` RBAC & logout purge) — Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_auth.py`; Green Stage 2: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check src/models.py src/database.py alembic/versions/0004_driver_rankings_and_excused_attendance.py src/ranking_engine.py src/ranking_store.py src/auth.py src/schedule_manager.py tests/test_persistence.py tests/test_migrations.py tests/test_neon_integration.py tests/test_ranking_engine.py tests/test_ranking_store.py tests/test_auth.py` and `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`.
- **Handoff:** Pure ranking engine and Manager-only async store (with RBAC allowed/denied, roster-reload survival, and logout purge) pass Python Stage 2 and `_evidence.py check`.

---

## Wave 3: Attendance and Solver (Parallel — 2 tracks)

**Model:** Gemini 4 Carbon (Medium) — CP-SAT feasibility, objective scaling and hard-floor guarantees on the solver track *(Fresh chat)*

```text
/swarm Execute Wave 3 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`. Stop and report on failure. Confirm the Task 4 gate and handoff, then record the clean base SHA with `git rev-parse HEAD`.
- Track A (workspace: share, model: Gemini 4 Neon (Medium)): @attendance, Tasks 5 then 6.
- Track B (workspace: share, model: Gemini 4 Carbon (Medium) — CP-SAT feasibility and objective scaling): @solver, Tasks 7 then 8.
Dispatch both from that SHA before waiting for either. Follow the Wave 3 verification and integration rules below. One shared read-only @verifier checks both tracks. Only the coordinator integrates and commits the handoff.
```

**Entry and ownership.** In the full Swarm trial, use this launcher on the existing board. The standalone wave header reflects the highest track requirement. Keep the session coordinator on the selected Neon Extra model. This schedule supersedes the old single-goal launch note in the initial handoff. After Task 4 has passed Stage 2 and evidence checks, create two distinct native working copies of this same repository. Before either writer starts, confirm distinct working directories and branches, the identical base SHA and clean trees. Run DevKit from each track root with the trial’s Python 3.12 interpreter. If native worktrees omit ignored dependencies, invoke the coordinator’s `.venv/Scripts/python.exe` directly. Verify that `src` imports from the current track and never copy receipts. Resolve every task file by its repository-relative label inside its own working copy. Never edit the coordinator checkout through an absolute documentation link. Stop and report a missing dependency, an unavailable isolated workspace or wrong routing. Do not silently serialize the experiment.

**Concurrent work.** Check the two authors’ requested, roster and transcript models first. Release both together before waiting on either task, and record actual edit or test overlap separately from dispatch. Each edits only its two tasks’ declared files, including tests. Keep `src/models.py`, `src/database.py`, `src/ranking_engine.py` and `alembic/versions/0004_driver_rankings_and_excused_attendance.py` frozen. If either track needs a contract change, stop and flag it to the coordinator. No cross-track imports or shared mutable state. Only the coordinator edits `docs/HANDOFF.md`. Each author lands separate mechanical format prep commits for listed legacy debt, follows Red → Green, runs Stage 1 and commits each concern. Track A also runs the full Task 6 gate below. Keep tests, caches and Git writes isolated per working copy.

**Verification before merging.** Each author sends the same read-only @verifier its base and tip SHAs, task results and raw output of `git diff <base-sha> -- src/models.py src/database.py src/ranking_engine.py alembic/versions/0004_driver_rankings_and_excused_attendance.py`, including an explicitly empty result. From each clean track tree, @verifier independently repeats that diff, checks `git diff --name-only <base-sha>..HEAD` against ownership, verifies tests and routing, and rejects changed contracts, overlapping edits or mocks of local collaborators. Allow one correction per track, then report any unresolved blocker. Preserve the Task 20 reviewer’s independence.

**Join before Task 9.** After both tracks clear, the coordinator records their tips in a committed handoff checkpoint. Then merge those exact tips one at a time into the feature branch. Never merge into `main`. Stop on ownership conflicts. Re-run the Task 6 Python Stage 2 command on the integrated branch, adding `src/mid_cycle_freeze.py src/solver.py tests/test_mid_cycle_freeze.py tests/test_solver.py` and any other changed Python targets to its file list. Include merge resolutions, regenerate any missing receipts locally and run `_evidence.py check`. Record actual models, worker start and finish times, overlap, both tips, integrated SHA, per-commit stats and gate results in one merged wave handoff. Commit it, confirm `_evidence.py check` and `_receipt.py check --scoped` on the clean integrated head, then retire the two merged workers. Task 9 remains blocked until this join passes.

### Track A — Excused attendance, redaction and Daily Quick-Log

#### Task 5: Extend Call-Out Service With Excused Categories, 1-Click Reclassification & Non-Manager Redaction
- **Model:** Gemini 4 Neon (Medium) — transactional row-locked call-out updates, natural-key upsert fallback, and `D-003` non-Manager redaction
- **Files:** [src/swap_routes.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/swap_routes.py) *(edit — add excused args, `_execute_update_call_out_excused`, Driver redaction)*, [tests/test_swap_routes.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_swap_routes.py) *(edit — test excused call-out logging, parity validation, and 1-click toggle)*, [tests/test_role_enforcement.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_role_enforcement.py) *(edit — test Unauthenticated/Driver/Manager RBAC and redaction)*
- **Serves:** A4, A9
- **Outcome & Guardrails:** Extends `CallOutRecordResponse` and `_execute_mark_slot_called_out` with validated `is_excused`/`incident_category`, adds row-locked Manager-only `_execute_update_call_out_excused` (supporting grid-only upsert), and redacts excused fields to `None` for Drivers; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_swap_routes.py tests/test_role_enforcement.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/swap_routes.py tests/test_swap_routes.py tests/test_role_enforcement.py`.

#### Task 6: Extend Tardiness CRUD, Daily Quick-Log Listing & Denominator-Excluding Attendance Summaries
- **Model:** Gemini 4 Neon (Medium) — attendance denominator math, legacy key parity, and pure DB-backed ranking snapshot wiring
- **Files:** [src/attendance_service.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/attendance_service.py) *(edit — excused tardy CRUD, `list_scheduled_shifts_for_date`, excused metrics)*, [src/ranking_store.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ranking_store.py) *(edit — wire pure DB attendance aggregation into `compute_live_ranking_snapshots_db`)*, [tests/test_persistence.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_persistence.py) *(edit — test excused tardies, quick-log roster, and denominator exclusion)*, [tests/test_ranking_store.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_ranking_store.py) *(edit — test `_bg_loop`-safe live ranking snapshot evaluation from DB)*
- **Serves:** A4, A9
- **Outcome & Guardrails:** Adds excused tardiness logging/toggle, `list_scheduled_shifts_for_date`, and excused-excluding `attendance_summaries` (keeping legacy dict keys intact), and completes `_bg_loop`-safe `compute_live_ranking_snapshots_db` (`D-013d` cutoff); follows `docs/INVARIANTS.md`.
- **Verification:** Stage 2 (persisted excused attendance mutations, `D-003` redaction & DB-backed ranking evaluation) — Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_persistence.py tests/test_ranking_store.py`; Green Stage 2: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check src/models.py src/database.py alembic/versions/0004_driver_rankings_and_excused_attendance.py src/ranking_engine.py src/ranking_store.py src/auth.py src/schedule_manager.py src/swap_routes.py src/attendance_service.py tests/test_persistence.py tests/test_migrations.py tests/test_neon_integration.py tests/test_ranking_engine.py tests/test_ranking_store.py tests/test_auth.py tests/test_swap_routes.py tests/test_role_enforcement.py` and `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`.
- **Handoff:** Excused call-outs/tardies, Driver redaction, Daily Quick-Log helper, and DB-backed ranking snapshots pass Python Stage 2 and `_evidence.py check`.

### Track B — Mid-cycle target allocation and CP-SAT integration

#### Task 7: Add Rank-Prioritized Phases A–D Target Allocation to Mid-Cycle Freeze
- **Model:** Gemini 4 Carbon (Medium) — mathematical target feasibility, hard-floor protection under groundings, and weekend-rest capacity clamping
- **Files:** [src/mid_cycle_freeze.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/mid_cycle_freeze.py) *(edit — add rank-prioritized Phases A–D and partial-snapshot fallback)*, [tests/test_mid_cycle_freeze.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_mid_cycle_freeze.py) *(edit — test Phases A–D, grounding cuts, locked-over-cap, and Legacy parity)*
- **Serves:** A5
- **Outcome & Guardrails:** Extends `compute_crew_aware_scaled_targets` with Phases A–D (Hard Floor first, Effective Min by rank, top-down surplus, descending-rank grounding cuts per `D-013b`), plus `D-013a` utilization spillover above Tier 2 `eff_max_wkly` up to `base_max_wkly` only if fleet demand exceeds Tier 1+2 soft capacity; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_mid_cycle_freeze.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/mid_cycle_freeze.py tests/test_mid_cycle_freeze.py`.

#### Task 8: Integrate Hard Floors, Rank Shift Priority & Preference Scaling into CP-SAT Solver
- **Model:** Gemini 4 Carbon (Medium) — CP-SAT penalty calibration against coverage, weekend rest, 6-day consecutive cap, 2-crew, and Pass 2 Fill-In constraints
- **Files:** [src/solver.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/solver.py) *(edit — accept `ranking_snapshots`, soft `eff_max_wkly` cap, hard floor, rank weights)*, [tests/test_solver.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_solver.py) *(edit — test rank shifts, floor, shortage spillover, grounding, 2-crew, Legacy)*
- **Serves:** A5
- **Outcome & Guardrails:** Wires `ranking_snapshots` into CP-SAT keeping hard `max(base_max_wkly, locked_w)` and `-180_000` soft `eff_max_wkly` cap (`D-013a` maximizes utilization), `-80_000` Hard Floor, `-35_000` soft `eff_min_wkly`, monotonic rank/preference weights, Pass 2 Fill-In, and Legacy parity; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_solver.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/solver.py tests/test_solver.py`.
- **Handoff:** Mid-cycle rank allocation and CP-SAT rank-priority solver pass deterministic Stage 1 suites with Legacy Fair-Share parity intact.

---

## Wave 4: Persistence and Solve Integration (Sequential — 1 chat)

### Chat 4A: Persistence, Serialization, Excel Import & `_bg_loop`-Safe Solve Seam Wiring
**Model:** Gemini 4 Neon (Medium) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Confirm the Wave 3 handoff names both merged track tips and a passing integrated Stage 2 gate. Stop if either track or the gate is missing.
Execute Wave 4 / Task 9 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Land a mechanical `ruff format` prep commit on legacy unformatted files in `Files` before the behavioral commit (`AGENTS.md` §5.2). Run Stage 2 (`--full-suite --security --format-check`) and `_evidence.py check` for shared solver/persistence contracts, record results in @docs/HANDOFF.md, and commit.
```

#### Task 9: Propagate `hard_min_wkly`, Rank Config & Live DB Snapshots Across Persistence, Serialization & Excel Import
- **Model:** Gemini 4 Neon (Medium) — cross-layer persistence upserts, `_bg_loop` thread-safe ranking load, and Excel import preservation seam
- **Files:** [src/serialization.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/serialization.py) *(edit — serialize/deserialize `hard_min_wkly` and `SolverConfig` rank fields)*, [src/state_persistence.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/state_persistence.py) *(edit — upsert new columns and load DB ranking snapshots off `_bg_loop`)*, [src/schedule_manager.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/schedule_manager.py) *(edit — pass ranking snapshots in `build_next_block_schedule_for_stack`)*, [src/excel_importer.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/excel_importer.py) *(edit — preserve `hard_min_wkly` on workbook import)*, [tests/test_serialization.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_serialization.py) *(edit — test round-trip of `hard_min_wkly` and rank config)*, [tests/test_state_persistence.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_state_persistence.py) *(edit — test thread-isolated DB solve with rankings and RBAC)*, [tests/test_excel_and_calendar.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_excel_and_calendar.py) *(edit — test Excel import preserves `hard_min_wkly`)*
- **Serves:** A5, A7, A9
- **Outcome & Guardrails:** Persists and round-trips `hard_min_wkly` and rank config across DB upserts, serialization, and Excel imports, and loads live DB `ranking_snapshots` in `_persist_and_sync_state_async` and stack builds with zero `st.session_state` reads on `_bg_loop`; follows `docs/INVARIANTS.md`.
- **Verification:** Stage 2 (shared solver/persistence contracts & `_bg_loop` thread isolation) — Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_serialization.py tests/test_state_persistence.py tests/test_excel_and_calendar.py`; Green Stage 2: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check src/models.py src/database.py alembic/versions/0004_driver_rankings_and_excused_attendance.py src/ranking_engine.py src/ranking_store.py src/auth.py src/schedule_manager.py src/swap_routes.py src/attendance_service.py src/mid_cycle_freeze.py src/solver.py src/serialization.py src/state_persistence.py src/excel_importer.py tests/test_persistence.py tests/test_migrations.py tests/test_neon_integration.py tests/test_ranking_engine.py tests/test_ranking_store.py tests/test_auth.py tests/test_swap_routes.py tests/test_role_enforcement.py tests/test_mid_cycle_freeze.py tests/test_solver.py tests/test_serialization.py tests/test_state_persistence.py tests/test_excel_and_calendar.py` and `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`.
- **Handoff:** All solver, mid-cycle freeze, serialization, DB upsert, and Excel import seams pass Python Stage 2 and `_evidence.py check`.

---

## Wave 5: Interactive Board Right-Click / Touch Attendance Quick-Log (Sequential — 2 chats)

### Chat 5A: React/TypeScript Context Menu, Touch Trigger & Vite Bundle Rebuild
**Model:** Gemini 4 Hydrogen (High) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 5 / Task 10 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run TypeScript Stage 1 + `npm run format:check` + Vite build parity (`git diff --exit-code src/ui/interactive_board/frontend/build/`), commit cleanly, record results in @docs/HANDOFF.md, and commit.
```

#### Task 10: Add Manager Live Quick-Log Context Menu & Touch `⋮` Trigger to Interactive Board Frontend
- **Model:** Gemini 4 Hydrogen (High) — spec-driven TypeScript event contract, floating context menu UI, Vitest tests, and Vite bundle rebuild
- **Files:** [src/ui/interactive_board/frontend/src/types.ts](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/interactive_board/frontend/src/types.ts) *(edit — add `canQuickLogAttendance` and `BoardAttendanceActionEvent`)*, [src/ui/interactive_board/frontend/src/BoardGrid.tsx](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/interactive_board/frontend/src/BoardGrid.tsx) *(edit — add right-click menu and `⋮` touch button on assigned seats)*, [src/ui/interactive_board/frontend/src/App.tsx](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/interactive_board/frontend/src/App.tsx) *(edit — emit `attendance_action` and lock out while edits staged)*, [src/ui/interactive_board/frontend/src/styles.css](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/interactive_board/frontend/src/styles.css) *(edit — style floating attendance menu and `⋮` button)*, [src/ui/interactive_board/frontend/src/BoardGrid.test.tsx](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/interactive_board/frontend/src/BoardGrid.test.tsx) *(edit — test context menu, `⋮` button, Escape close, staged-edit lockout)*
- **Serves:** A6, A9
- **Outcome & Guardrails:** Adds `canQuickLogAttendance` and `BoardAttendanceActionEvent` across React board sources with right-click + `⋮` touch menu on assigned seats (disabled when `dbReadError` or `staging.edits.length > 0`) and rebuilds committed `frontend/build/` (`D-011`); follows `docs/INVARIANTS.md`.
- **Verification:** From `src/ui/interactive_board/frontend/`: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-ts-build/scripts/run_ts_checks.py" --build src/types.ts src/BoardGrid.tsx src/App.tsx src/BoardGrid.test.tsx` and `npm run format:check`; from repo root (after committing rebuilt bundle): `git diff --exit-code src/ui/interactive_board/frontend/build/`.
- **Handoff:** Frontend context menu, touch trigger, Vitest tests, and committed `frontend/build/` assets pass TS checks and Biome format parity.

---

### Chat 5B: Python Quick-Log Payload Flag, Event Parser, Attendance Dialog & Live Master Board Wiring
**Model:** Gemini 4 Neon (Medium) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 5 / Tasks 11–12 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run Stage 1 and commit each concern. At handoff, run dual-stack Stage 2 (Python + TypeScript + Vite bundle parity) and `_evidence.py check` for the cross-stack RBAC/dialog contract. Record results in @docs/HANDOFF.md and commit.
```

#### Task 11: Gate `canQuickLogAttendance` Payload Flag & Parse `InteractiveBoardAttendanceEvent`
- **Model:** Gemini 4 Neon (Medium) — cross-stack RBAC payload gate (`read_only` Live vs Draft/Past/Driver) and `event_id` deduplication seam
- **Files:** [src/board_actions.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/board_actions.py) *(edit — add `allow_quick_log_attendance` and emit `canQuickLogAttendance`)*, [src/ui/interactive_board/__init__.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/interactive_board/__init__.py) *(edit — parse `attendance_action` while keeping `read_only` safe)*, [tests/test_board_actions.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_board_actions.py) *(edit — test `canQuickLogAttendance` True only on Manager Live healthy)*, [tests/test_interactive_board_component.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_interactive_board_component.py) *(edit — test `attendance_action` parsing, dedupe, and `read_only` rejection)*
- **Serves:** A6, A9
- **Outcome & Guardrails:** Emits `canQuickLogAttendance` strictly when Manager + Live + `not db_read_error` (never Driver, Draft, or Past) and parses/deduplicates `InteractiveBoardAttendanceEvent` while continuing to block `pickup_tap`/`save_edits` in `read_only`; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_board_actions.py tests/test_interactive_board_component.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/board_actions.py src/ui/interactive_board/__init__.py tests/test_board_actions.py tests/test_interactive_board_component.py`.

#### Task 12: Add `attendance_quick_log_dialog` & Wire Live Master Board Right-Click Dispatch
- **Model:** Gemini 4 Neon (Medium) — `@st.dialog` single-dialog/dismissal lifecycle, stacked-block dispatch, and `D-003` redacted email alerts
- **Files:** [src/ui/board_dialogs.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/board_dialogs.py) *(edit — add Manager-only `attendance_quick_log_dialog` with redacted email)*, [src/ui/master_board.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/master_board.py) *(edit — render React Live board with Edit OFF and dispatch attendance events)*, [tests/test_board_dialogs.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_board_dialogs.py) *(edit — test quick-log dialog RBAC, excused/tardy writes, redacted email)*, [tests/test_interactive_master_board.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_interactive_master_board.py) *(edit — test Live Edit OFF/ON dispatch, stacked single-dialog, Past read-only)*
- **Serves:** A6, A9
- **Outcome & Guardrails:** Adds `attendance_quick_log_dialog` (`require_manager`, excused/unexcused absence & tardy modes, redacted open-shift email, scoped flash banner) and renders interactive Live Master Board with Edit Mode OFF or ON under single-dialog guard; follows `docs/INVARIANTS.md`.
- **Verification:** Stage 2 (cross-stack Live Board quick-log RBAC, dialog lifecycle & Vite bundle parity) — Python from repo root: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check src/models.py src/database.py alembic/versions/0004_driver_rankings_and_excused_attendance.py src/ranking_engine.py src/ranking_store.py src/auth.py src/schedule_manager.py src/swap_routes.py src/attendance_service.py src/mid_cycle_freeze.py src/solver.py src/serialization.py src/state_persistence.py src/excel_importer.py src/board_actions.py src/ui/interactive_board/__init__.py src/ui/board_dialogs.py src/ui/master_board.py tests/test_persistence.py tests/test_migrations.py tests/test_neon_integration.py tests/test_ranking_engine.py tests/test_ranking_store.py tests/test_auth.py tests/test_swap_routes.py tests/test_role_enforcement.py tests/test_mid_cycle_freeze.py tests/test_solver.py tests/test_serialization.py tests/test_state_persistence.py tests/test_excel_and_calendar.py tests/test_board_actions.py tests/test_interactive_board_component.py tests/test_board_dialogs.py tests/test_interactive_master_board.py`; TS from `src/ui/interactive_board/frontend/`: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-ts-build/scripts/run_ts_checks.py" --full-suite --security --build --audit src/types.ts src/BoardGrid.tsx src/App.tsx src/BoardGrid.test.tsx` and `npm run format:check`; from repo root: `git diff --exit-code src/ui/interactive_board/frontend/build/` and `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`.
- **Handoff:** Right-click and touch `⋮` Live Board attendance quick-log works end-to-end with dual-stack Stage 2 and `_evidence.py check` green.

---

## Wave 6: Manager UI Tabs, Draft Comparison Visuals & E2E Scenarios (Sequential — 3 chats)

### Chat 6A: Manager-Only Rankings Tab, App Routing, Sidebar Toggle & Roster Add Seam
**Model:** Gemini 4 Hydrogen (High) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 6 / Tasks 13–14 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Land a mechanical `ruff format` prep commit on legacy unformatted files in `Files` before behavioral commits (`AGENTS.md` §5.2). Run Stage 1 and commit each concern. Record results in @docs/HANDOFF.md and commit.
```

#### Task 13: Build Manager-Only `🏆 Driver Rankings & Priority` UI Tab
- **Model:** Gemini 4 Hydrogen (High) — spec-driven Streamlit Manager tab following existing repo tab patterns
- **Files:** [src/ui/rankings_tab.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/rankings_tab.py) *(create — policy bar, weighted stats, CSV I/O, AM/PM leaderboards, overrides)*, [tests/test_rankings_tab_ui.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_rankings_tab_ui.py) *(create — test Manager gate, degraded lockout, CSV upload, override saves)*
- **Serves:** A2, A3, A7, A9
- **Outcome & Guardrails:** Creates `src/ui/rankings_tab.py` gated by `require_manager()` and `db_degraded` with Two-Tier threshold presets (`100%/95%/90%`), custom stat CRUD, `Hard Floor` + stat matrix, CSV upload/download, AM/PM leaderboards, and inline rank overrides; follows `docs/INVARIANTS.md`.
- **Verification:** Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/ui/rankings_tab.py tests/test_rankings_tab_ui.py`.

#### Task 14: Wire Rankings Tab in `app.py`, Rank Toggle in `sidebar.py` & Hard Floor in `components.py`
- **Model:** Gemini 4 Hydrogen (High) — role-gated tab routing, sidebar solver config wiring, and roster add-driver seam
- **Files:** [app.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/app.py) *(edit — add Manager-only `🏆 Driver Rankings & Priority` tab)*, [src/ui/sidebar.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/sidebar.py) *(edit — add Rank-Prioritized toggle, `hard_min_wkly` token, draft snapshots)*, [src/ui/components.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/components.py) *(edit — set `hard_min_wkly` when adding new drivers)*, [tests/test_ui_auth_gate.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_ui_auth_gate.py) *(edit — verify Rankings tab never renders for Drivers or unauthenticated)*, [tests/test_ui_caching.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_ui_caching.py) *(edit — verify `hard_min_wkly` changes Excel revision token)*, [tests/test_stacking_and_control_panel.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_stacking_and_control_panel.py) *(edit — verify Add Driver sets valid `hard_min_wkly`)*
- **Serves:** A7, A9
- **Outcome & Guardrails:** Registers the Manager-only Rankings tab in `app.py`, wires the Sidebar Rank-Prioritized toggle, `hard_min_wkly` revision token, and Draft solve ranking snapshots, and sets clamped `hard_min_wkly` on Add Driver; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_ui_auth_gate.py tests/test_ui_caching.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" app.py src/ui/sidebar.py src/ui/components.py tests/test_ui_auth_gate.py tests/test_ui_caching.py tests/test_stacking_and_control_panel.py`.
- **Handoff:** Rankings tab, Manager-only app routing, Sidebar toggle/token, and Add Driver `hard_min_wkly` seam pass Stage 1.

---

### Chat 6B: Attendance Daily Quick-Log, Control Panel & Availability Rules Integration
**Model:** Gemini 4 Hydrogen (High) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 6 / Tasks 15–16 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Land a mechanical `ruff format` prep commit on legacy unformatted files in `Files` before behavioral commits (`AGENTS.md` §5.2). Run Stage 1 and commit each concern. Record results in @docs/HANDOFF.md and commit.
```

#### Task 15: Upgrade Attendance Tab With Daily Quick-Log Roster & 1-Click Excused Reclassification
- **Model:** Gemini 4 Hydrogen (High) — Streamlit Attendance tab extension preserving existing legacy test contracts
- **Files:** [src/ui/callout_stats_tab.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/callout_stats_tab.py) *(edit — add Daily Quick-Log, excused KPIs, 1-click Excused toggle)*, [tests/test_availability_and_callout_ui.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_availability_and_callout_ui.py) *(edit — test Daily Quick-Log, 1-click toggle, redacted email, legacy dict fallback)*
- **Serves:** A4, A7, A9
- **Outcome & Guardrails:** Adds Daily Quick-Log roster sheet (redacted open-shift email on vacate), moves ad-hoc driver form into expander with Excused selector, displays Unexcused vs. Excused KPIs safely with `.get()` fallbacks, and adds 1-click Excused toggle on Incident Log; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_availability_and_callout_ui.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/ui/callout_stats_tab.py tests/test_availability_and_callout_ui.py`.

#### Task 16: Add Editable Hard Floor & Rank/Tier Previews to Control Panel & Availability Rules
- **Model:** Gemini 4 Hydrogen (High) — table editor column additions and Control Panel solver snapshot forwarding
- **Files:** [src/ui/control_panel_tab.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/control_panel_tab.py) *(edit — add Hard Floor, rank preview columns, stack/draft snapshots)*, [src/ui/availability_rules_tab.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/availability_rules_tab.py) *(edit — add editable Hard Floor and read-only rank preview columns)*, [tests/test_stacking_and_control_panel.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_stacking_and_control_panel.py) *(edit — test Hard Floor save/clamping and stack/draft solver snapshots)*, [tests/test_availability_and_callout_ui.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_availability_and_callout_ui.py) *(edit — test Availability Rules Hard Floor persistence and rank preview)*
- **Serves:** A5, A7
- **Outcome & Guardrails:** Adds editable `Hard Floor` (`hard_min_wkly <= min_wkly`) and read-only `Shift Rank`/`Tier`/`Eff Min–Max` preview columns in Control Panel and Availability Rules, and forwards live `ranking_snapshots` into Control Panel stack and draft solves; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_stacking_and_control_panel.py tests/test_availability_and_callout_ui.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/ui/control_panel_tab.py src/ui/availability_rules_tab.py tests/test_stacking_and_control_panel.py tests/test_availability_and_callout_ui.py`.
- **Handoff:** Attendance Daily Quick-Log, 1-click Excused toggle, and Control Panel / Availability Rules Hard Floor & rank previews pass Stage 1.

---

### Chat 6C: Draft Sandbox Ranking Integration, Worked vs. OFF Comparison Visuals & E2E Scenario Suite
**Model:** Gemini 4 Neon (Medium) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 6 / Tasks 17–19 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Land a mechanical `ruff format` prep commit on legacy unformatted files in `Files` (`tests/test_schedule_diff.py`) before behavioral commits (`AGENTS.md` §5.2). Run Stage 1 and commit each concern. At handoff, run full dual-stack Stage 2 (Python + TypeScript + Vite bundle parity) and `_evidence.py check` for milestone completion before Wave 7 review. Record results in @docs/HANDOFF.md and commit.
```

#### Task 17: Wire Hard Floor, Rank Previews & Rank-Prioritized Solve Toggle into Draft Sandbox
- **Model:** Gemini 4 Hydrogen (High) — Draft Sandbox driver editor and rank-prioritized A/B solve wiring
- **Files:** [src/ui/draft_sandbox_tab.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/draft_sandbox_tab.py) *(edit — preserve/edit `hard_min_wkly`, show rank previews, wire solve toggle)*, [tests/test_draft_and_master_ui.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_draft_and_master_ui.py) *(edit — test Draft `hard_min_wkly` save and Rank-Prioritized ON vs OFF solves)*
- **Serves:** A5, A7
- **Outcome & Guardrails:** Adds editable `Hard Floor`, read-only `Shift Rank`/`Tier`/`Eff Min–Max` columns, and a Draft Rank-Prioritized toggle passing live `ranking_snapshots` into Draft solves for side-by-side ON vs. OFF comparison without resetting `hard_min_wkly`; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_draft_and_master_ui.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/ui/draft_sandbox_tab.py tests/test_draft_and_master_ui.py`.

#### Task 18: Upgrade Draft vs. Previous Individual Comparison Visual Clarity & Color Legend
- **Model:** Gemini 4 Hydrogen (High) — HTML card/DataFrame styling and `test_schedule_diff.py` alignment
- **Files:** [src/ui/draft_sandbox_tab.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/src/ui/draft_sandbox_tab.py) *(edit — blue Worked vs dashed slate OFF cards/rows, strikethrough, legend)*, [tests/test_schedule_diff.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_schedule_diff.py) *(edit — verify Worked/OFF/Removed/Added/Changed/Called-Out visuals and legend)*
- **Serves:** A8
- **Outcome & Guardrails:** Distinguishes blue `Worked (Same)` from dashed muted-slate `OFF` in comparison cards and table rows, adds strikethrough on `Removed` shifts and a compact visual legend, and keeps `src/schedule_diff.py` diff kinds backwards-compatible; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_schedule_diff.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/ui/draft_sandbox_tab.py tests/test_schedule_diff.py`.

#### Task 19: Add Non-Mocked End-to-End Scenario Suite, Finalize `D-013` Docs & Run Dual-Stack Stage 2 Gate
- **Model:** Gemini 4 Neon (Medium) — cross-layer non-mocked E2E integration scenarios covering DB → Attendance → Ranking → Freeze → Solver → Board/RBAC
- **Files:** [tests/test_ranking_e2e_scenarios.py](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/tests/test_ranking_e2e_scenarios.py) *(create — realistic multi-layer E2E workflows with zero mocked `src/` collaborators)*, [docs/DECISIONS.md](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/docs/DECISIONS.md) *(edit — sync `D-013` implementation notes before review)*
- **Serves:** A1, A2, A3, A4, A5, A6, A7, A8, A9, A10
- **Outcome & Guardrails:** Adds realistic E2E scenarios (excused PTO reclassification restoring Tier 1, Tier 2 linear scaling + Hard Floor guarantee, mid-cycle van grounding descending-rank cuts, manual pin + preferred van win, Driver/Unauthenticated privacy denial) and passes dual-stack Stage 2; follows `docs/INVARIANTS.md`.
- **Verification:** Stage 2 (milestone implementation complete; run both stacks before Wave 7 review) — Python from repo root: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check app.py src/models.py src/database.py alembic/versions/0004_driver_rankings_and_excused_attendance.py src/ranking_engine.py src/ranking_store.py src/auth.py src/schedule_manager.py src/swap_routes.py src/attendance_service.py src/mid_cycle_freeze.py src/solver.py src/serialization.py src/state_persistence.py src/excel_importer.py src/board_actions.py src/ui/interactive_board/__init__.py src/ui/board_dialogs.py src/ui/master_board.py src/ui/rankings_tab.py src/ui/callout_stats_tab.py src/ui/control_panel_tab.py src/ui/availability_rules_tab.py src/ui/draft_sandbox_tab.py src/ui/sidebar.py src/ui/components.py tests/test_persistence.py tests/test_migrations.py tests/test_neon_integration.py tests/test_ranking_engine.py tests/test_ranking_store.py tests/test_auth.py tests/test_swap_routes.py tests/test_role_enforcement.py tests/test_mid_cycle_freeze.py tests/test_solver.py tests/test_serialization.py tests/test_state_persistence.py tests/test_excel_and_calendar.py tests/test_board_actions.py tests/test_interactive_board_component.py tests/test_board_dialogs.py tests/test_interactive_master_board.py tests/test_rankings_tab_ui.py tests/test_ui_auth_gate.py tests/test_ui_caching.py tests/test_stacking_and_control_panel.py tests/test_availability_and_callout_ui.py tests/test_draft_and_master_ui.py tests/test_schedule_diff.py tests/test_ranking_e2e_scenarios.py`; TS from `src/ui/interactive_board/frontend/`: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-ts-build/scripts/run_ts_checks.py" --full-suite --security --build --audit src/types.ts src/BoardGrid.tsx src/App.tsx src/BoardGrid.test.tsx` and `npm run format:check`; from repo root: `git diff --exit-code src/ui/interactive_board/frontend/build/` and `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`.
- **Handoff:** All 7 implementation components and E2E scenarios pass dual-stack Stage 2 and `_evidence.py check`; branch ready for isolated Wave 7 review.

---

## Wave 7: Independent Read-Only Adversarial Code Review & Final Sign-Off Gate (Sequential — 1 chat)

### Chat 7A: Independent Read-Only Adversarial Code Review
**Model:** Gemini 4 Carbon (Medium) — CP-SAT solver math, Alembic schema migration, and `D-003` Manager-only RBAC security review *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Run read-only adversarial-code-review on commits main..HEAD using only @docs/ROADMAP.md and @docs/INVARIANTS.md, taking the first-pass diff from `blind_diff.py main`; run Python and TypeScript Stage 2 yourself without `--reuse-stage2`, verify `git diff --exit-code src/ui/interactive_board/frontend/build/`, confirm `_evidence.py check`, and end with Ship/Block.
```

#### Task 20: [isolated] Read-Only Adversarial Code Review & Fresh Dual-Stack Stage 2 Gate
- **Model:** Gemini 4 Carbon (Medium) — security-critical `D-003` RBAC, Alembic migration reversibility, and CP-SAT solver math audit
- **Files:** None *(read-only adversarial review of `main..HEAD`)*
- **Serves:** A1, A2, A3, A4, A5, A6, A7, A8, A9, A10
- **Outcome & Guardrails:** Audits `main..HEAD` via `blind_diff.py main` without `@docs/HANDOFF.md`, runs fresh dual-stack Stage 2 without `--reuse-stage2` plus `_evidence.py check`, and emits advisory `Ship` or `Block` (any remediation requires fresh re-verification + delta review); follows `docs/INVARIANTS.md`.
- **Verification:** Full fresh dual-stack Stage 2 without `--reuse-stage2` (all branch-changed Python files via `run_checks.py --full-suite --security --format-check`, all branch-changed TS files via `run_ts_checks.py --full-suite --security --build --audit` + `npm run format:check`, `git diff --exit-code src/ui/interactive_board/frontend/build/`, `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`) + owner manual walkthrough of `A1`–`A10` logged as `Owner sign-off: <date> — A1–A10 pass` in `docs/HANDOFF.md` before merging to `main`.

---

## Wave Execution & Fresh-Chat Map

| Wave / Chat | Tasks | Mode | Model | Handoff Boundary |
|---|---|---|---|---|
| Wave 1 / Chat 1A | Task 1 | sequential chat | Gemini 4 Neon (Medium) | Stage 1 (branch cut, domain models & normalized ORM schema) |
| Wave 1 / Chat 1B | Task 2 | isolated chat | Gemini 4 Neon (High) | Stage 2 (Alembic migration `0004` upgrade/downgrade/upgrade & PG SQL parity) |
| Wave 2 / Chat 2A | Tasks 3–4 | batched chat | Gemini 4 Neon (High) | Stage 2 (pure ranking engine, Manager-only async store, roster-reload durability & logout purge) |
| Wave 3 | Tasks 5–8 | `/swarm` | Gemini 4 Carbon (Medium) | A (Neon Medium) 5 → 6 and B (Carbon Medium) 7 → 8 in parallel. Task 6 Stage 2, then verified merge and integrated Stage 2 before Task 9. |
| Wave 4 / Chat 4A | Task 9 | sequential chat | Gemini 4 Neon (Medium) | Stage 2 (serialization, DB upserts, Excel import `hard_min_wkly` & `_bg_loop` solves) |
| Wave 5 / Chat 5A | Task 10 | sequential chat | Gemini 4 Hydrogen (High) | Stage 1 + Vite build parity (frontend context menu, touch `⋮` & committed bundle) |
| Wave 5 / Chat 5B | Tasks 11–12 | batched chat | Gemini 4 Neon (Medium) | Stage 2 (cross-stack `canQuickLogAttendance` RBAC, dialog lifecycle & dual-stack parity) |
| Wave 6 / Chat 6A | Tasks 13–14 | batched chat | Gemini 4 Hydrogen (High) | Stage 1 (Rankings tab, Manager-only routing, Sidebar toggle/token & Add Driver seam) |
| Wave 6 / Chat 6B | Tasks 15–16 | batched chat | Gemini 4 Hydrogen (High) | Stage 1 (Attendance Daily Quick-Log, 1-click Excused & Control Panel/Rules previews) |
| Wave 6 / Chat 6C | Tasks 17–19 | batched chat | Gemini 4 Neon (Medium) | Stage 2 (Draft Sandbox rankings, Worked vs. OFF visuals, E2E suite & dual-stack gate) |
| Wave 7 / Chat 7A | Task 20 | isolated chat | Gemini 4 Carbon (Medium) | Stage 2 (read-only adversarial review, fresh dual-stack gate without `--reuse-stage2` & owner `A1`–`A10` sign-off) |
