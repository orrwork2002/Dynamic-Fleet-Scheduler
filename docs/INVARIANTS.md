# Project Invariants — Weighted Driver Ranking, Reliability Bounds & Excused Attendance

## Security, Access Control & `D-003` Privacy
- **Server-Side Manager-Only Enforcement:** Every ranking read/write (`src/ranking_store.py`), excused/tardiness mutation (`src/swap_routes.py`, `src/attendance_service.py`), quick-log board action (`src/board_actions.py`, `src/ui/board_dialogs.py`), and `.xlsx` export enforces `require_manager(auth_context)` failing closed when `auth_context is None`; UI visibility never substitutes for server checks.
- **Zero Driver-Side Leaks & Logout Purge:** Never expose ranking scores, tiers, override reasons, custom stats, or `isExcused`/`incidentCategory` details in Driver views, `CallOutRecordResponse` for non-Managers (`None`), board JSON payloads (`canQuickLogAttendance=False`), `.ics` exports, or open-shift broadcast emails; purge all manager-only ranking/quick-log keys in both `src/auth.py:logout_manager` and `src/schedule_manager.py:_clear_manager_only_session_state`.
- **Board Quick-Log Scope & Past Schedules Read-Only:** `canQuickLogAttendance` is `True` only for Manager Live boards when `not db_read_error` (never Driver View, Draft Sandbox, or Past Schedules); disable quick-log while unsaved staged drag-and-drop edits exist and keep `read_only` rejecting `pickup_tap`/`save_edits`.

## Data Integrity, Migrations & Layer Boundaries
- **Safe Reversible Migrations & Roster-Reload Survival:** Alembic `0004` is deltas-only with PG `lock_timeout='5s'`, `statement_timeout='30s'`, `NOT VALID` + `VALIDATE CONSTRAINT`, and verified `upgrade → downgrade → upgrade`; `driver_ranking_values` and `driver_rank_overrides` NEVER carry cascading FKs to `driver_profiles.name` so `save_persistent_app_state()` roster reloads never wipe stats or overrides.
- **Canonical Lock Order & Thread Safety (`D-008`):** Preserve `SELECT ... FOR UPDATE` order (`SystemConstraintParamsORM(1)` → `ActiveScheduleMetadataORM(1→2→3→4→5)`), never mutate primary assignments on non-solution solves (`INFEASIBLE`/`TIMEOUT`), and never read `st.session_state` or call `run_async()` inside `_bg_loop` coroutines (`compute_live_ranking_snapshots_db` reads PostgreSQL directly).
- **Zero New `streamlit` Imports & Shared Seam Parity:** `src/ranking_engine.py`, `src/ranking_store.py`, and `src/board_actions.py` import zero `streamlit`; propagate `hard_min_wkly` and `SolverConfig` rank fields through every constructor, serializer, DB upsert, Excel importer, and UI editor without silent resets.

## Math, Solver Feasibility & Verification
- **Ranking, Attendance & Hard-Floor Guarantees (`D-013a`):** Excused absences exclude from both reliability numerator and `effective_scheduled` denominator; DB/service enforce `is_excused`↔`incident_category` parity; CP-SAT maximizes vehicle utilization first via strict hierarchy: coverage (`-10_000_000`) > weekend rest (`-250_000`) > Tier 2 soft `eff_max_wkly` cap (`-180_000`, hard ceiling `max(base_max_wkly, locked_w)`) > Hard Floor (`-80_000`) > soft `eff_min_wkly` (`-35_000`) > rank/target/preferences, while keeping 6-day consecutive cap, 2-crew qualification, Pass 2 Fill-In isolation, and 100% Legacy Fair-Share parity when disabled.
- **Frontend Asset Parity & Real-Seam Verification (`D-011`):** Rebuild committed `src/ui/interactive_board/frontend/build/` on any frontend change, run `run_checks.py` and `run_ts_checks.py` (never raw `pytest`/`ruff`/`mypy`/`npm`) with real local collaborators (mock only SMTP/Gemini), and verify dual-stack Stage 2 + `_evidence.py check` before handoff or review.

## Driver scorecards · D-014a–i

- Manager-only. Reject absent auth context before any fallback. Protect every read, mutation, comparison, snapshot, worker and print. Scrub performance state on both exit paths. Prevent private data in alternate surfaces, logs, exports and stale sessions.
- Use canonical PT start dates, integer seconds, per-metric eligible counts, raw and adjusted values with reasons. Duty gaps affect only duty. Garage delay cannot determine attendance or rank.
- CSV 2 is authoritative. Never persist addresses or raw files. Red blocks, yellow requires explicit current acknowledgement, green/blue is automatic. Acknowledgement cannot validate a discrepant summary. Reject ambiguous identity and never auto-enroll drivers.
- One transaction per logical action. Respect D-008, ownership and stale-version checks. Undo preserves manual work and immutable history. Roster reload must preserve imported and manual data.
- Verified pooled speed only. Omit missing or undersampled inputs per driver, renormalize or use a badged 50. Cap eligible drive per shift before averaging. Maintain Stage 1 priority and the solver snapshot contract.
- Default source remains legacy. Require manager-reviewed comparison for activation. Preserve custom settings, pins, manual changes and published schedules. Snapshot committed imports and config changes atomically.
- Print only an escaped allowlist for one employee. No manager notes, other identities, tiers, ranks or bounds. No new dependencies, remote analytics, live personnel data, deployment or automatic activation.

### `D-014` Implementation References
- **Migration & Lower Store Seam:** Enforced via `0005_driver_scorecards` (`alembic/versions/0005_driver_performance_scorecards.py`) and flush-only lower seam `src/schedule_ledger_store.py` (see [SCORECARD_ARCHITECTURE.md](SCORECARD_ARCHITECTURE.md) and [SCORECARD_MANAGER_GUIDE.md](SCORECARD_MANAGER_GUIDE.md)).
