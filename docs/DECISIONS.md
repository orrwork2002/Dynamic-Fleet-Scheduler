# Architecture & Policy Decisions

Status values: **Accepted**, **Draft**, **Rejected**.

---

## `D-001` Shared App Passcode & Immediate Session Kickout
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** Store a salted `scrypt` hash and monotonic `passcode_version` in a dedicated `app_security_settings` table (seeded from `APP_ACCESS_PASSCODE` on first boot). `app.py` checks the entry gate before loading operational data or rendering the top hub banner; rotating the passcode increments `passcode_version` and invalidates open Driver sessions on their next interaction.

## `D-002` Fail-Closed Auth Defaults
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** Manager login (`DESIGNATED_MANAGER_EMAILS` + `MANAGER_PIN`) and initial `APP_ACCESS_PASSCODE` fail closed when unset; local demo defaults require explicit `DEV_DEMO_AUTH=true`. Zero plaintext PINs are stored in `st.session_state`; comparisons use constant-time `hmac.compare_digest` with uniform error messages and per-session backoff.

## `D-003` Individual Driver PINs & Driver View Privacy
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** After passing the shared app passcode gate, drivers self-register a 4–6 digit PIN (stored salted + `scrypt`-hashed in `driver_pins`) on first access; Dispatch Managers can reset forgotten driver PINs in Manager Mode. Driver View hides other drivers' free-text PTO/swap notes and masks other drivers' call-out attribution on the Master Board (status/slot only; full attribution/notes are Manager-only), requires a verified Driver PIN to view own notes/call-outs or submit requests as that driver, and rate-limits submissions.

## `D-004` Gemini AI Swapper Feature Flag
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** Gate `src/gemini_swap_assistant.py` behind `GEMINI_SWAP_ENABLED=false` (default off due to upstream high-demand instability), make `GEMINI_MODEL` env-configurable (default `gemini-2.5-flash-lite`), and enforce SDK timeout, `ValidationError` fallback to `clarify`, and strict target-driver/input validation.

## `D-005` Alembic Migrations & Normalized Schema Upgrades
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** Adopt Alembic (`alembic/` + `alembic.ini`) targeting a direct (non-`-pooler`) `LOCAL_DEV_DATABASE_URL` with `SET lock_timeout = '5s'` and `SET statement_timeout = '30s'`. Widen `shift` to `VARCHAR(32)` and `assigned_value` to `VARCHAR(128)`; create `app_security_settings`, `driver_pins`, and `email_dispatch_logs`; add nullable structured swap/PTO metadata columns on `swap_requests` (expand-and-contract).

## `D-006` Local `.env` Loading & Packaging Hygiene
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** Load `.env` via `python-dotenv` at startup alongside `.streamlit/secrets.toml`; move `pytest`/`pyinstaller` out of runtime dependencies; add `ruff`/`mypy` to `dev` extras; remove `--server.enableCORS false --server.enableXsrfProtection false` from `.devcontainer/devcontainer.json`.

## `D-007` Two-Milestone Split
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** Milestone 1 ships all Blocking/High security, auth, Neon/Alembic, concurrency, correctness, UX, and test fixes to `main`; Milestone 2 handles structural god-file splits (`swap_routes.py`, `database.py`, `swap_portal_tab.py`, `draft_sandbox_tab.py`) and full backend `streamlit` decoupling on top of Milestone 1's test suite.

## `D-008` Wave 5 Remediation Policies (Swap Revert, Case-Insensitive Driver PINs & Lock Order)
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** (1) Keep the Manager `"⏳ Reset Pending"` action in Swap Portal strictly for `Approved` requests (calling `_execute_swap_status_update(..., allow_revert=True)` with occupant and same-day double-booking guards on revert) and hide/disable it for `Pending`/`Declined` requests. (2) Enforce case-insensitive `driver_pins` uniqueness in PostgreSQL via forward Alembic migration `0002` (`uq_driver_pins_lower_name` on `lower(driver_name)`). (3) Standardize row locking across all transactions to `SystemConstraintParamsORM(1)` first, then `ActiveScheduleMetadataORM` strictly ascending (`1 → 2 → 3 → 4 → 5`), and forbid mutating `AssignmentRecordORM` or `ActiveScheduleMetadataORM(id=1)` on non-solution CP-SAT statuses (`INFEASIBLE`, `TIMEOUT`, `MODEL_INVALID`).

## `D-009` Driver Tap-to-Pick-Up Approval Policy
- **Status:** Accepted *(confirmed by owner 2026-12-10)*
- **Decision:** Tapping `★ OPEN SHIFT` or `★ OPEN SEAT` on the Live Master Board opens a Driver PIN–gated confirmation modal showing live eligibility/guardrail checks and submits a `Pending` open-shift pickup request via `_execute_swap_submit` (notifying Dispatch Managers and preserving the Swap Portal approval log). Driver tap-to-pickup is restricted strictly to `★ OPEN SHIFT` / `★ OPEN SEAT` cells; masked `CALLED OUT` cells are not tappable by Drivers (Managers must vacate a called-out shift to `OPEN` first if they want Drivers to self-tap it).

## `D-010` Live Board Drag-and-Drop Commit & Call-Out Policy
- **Status:** Accepted *(confirmed by owner 2026-12-10)*
- **Decision:** Manager drag-and-drop on the Live Master Board requires toggling `"✏️ Edit Live Schedule"`, stages moves/swaps locally with Undo until **"Review & Apply Live Changes"** is confirmed (with optional email notifications to affected drivers), and allows dropping a replacement driver directly onto a `CALLED OUT` cell to backfill it while keeping the 60-day `CallOutRecordORM` attendance ledger and the original driver's `CALLED OUT` entry in `driver_lookup` intact. `CALLED OUT` cells are drop-targets only (never draggable sources), so dragging a driver from another scheduled shift onto a `CALLED OUT` cell moves that driver into the slot and leaves the source shift `OPEN`.

## `D-011` Custom Interactive Board Component Asset Strategy
- **Status:** Accepted *(confirmed by owner 2026-12-10)*
- **Decision:** Build the bidirectional Streamlit component in React 18 + TypeScript 5 + `@dnd-kit/core` + `streamlit-component-lib` + Biome under `src/ui/interactive_board/frontend/` and commit the Vite production bundle under `src/ui/interactive_board/frontend/build/` (anchoring `/build/` in `.gitignore` so root Python builds remain ignored while `frontend/build/` stays tracked and skipped by `_receipt.py` / `run_ts_checks.py`), with CI build-parity verification (`git diff --exit-code src/ui/interactive_board/frontend/build/`) and automatic static HTML fallback if assets are absent.

## `D-012` Mobile Manager Tap-to-Edit Fallback
- **Status:** Accepted *(confirmed by owner 2026-12-10)*
- **Decision:** In addition to desktop/tablet pointer drag-and-drop, provide a tap-source → tap-target selection mode inside the component (reusing the same guardrail highlight evaluator and Undo staging reducer) so Dispatch Managers can move or swap shifts cleanly on touch phones across both Live and Draft boards without fighting vertical scroll gestures.

## `D-013` Weighted Driver Ranking, Dynamic Reliability Bounds, Excused Attendance & Manager-Only Privacy
- **Status:** Draft *(implemented across Waves 1–6 on branch `feat/driver-rankings-excused-attendance`; pending Wave 7 adversarial review & owner `A1`–`A10` sign-off; `D-013a` confirmed by owner 2026-12-21)*
- **Decision:** Introduce Manager-only weighted driver ranking (built-in `attendance_reliability_pct`, `on_time_pct`, `available_days_per_wk` plus custom numeric metrics with fleet-wide normalization and per-shift ranking), a Two-Tier Attendance Reliability gate with per-driver `hard_min_wkly` floors and anchored linear Tier 2 scaling, manual rank overrides with logged reasons, Excused absence/tardy tracking (`is_excused`, `incident_category`) excluded from both reliability penalty and `effective_scheduled` denominator, Live Master Board right-click/touch quick-log attendance dialogs, and high-contrast Worked vs. OFF Draft comparison styling. All ranking tables (`ranking_policy_configs`, `ranking_metric_definitions`, `driver_ranking_values`, `driver_rank_overrides`) live in dedicated normalized tables without cascading FKs to `driver_profiles.name` (so roster reloads never wipe stats/overrides) and enforce server-side `require_manager()` (`D-003`), with Driver `CallOutRecordResponse` redacting `isExcused`/`incidentCategory` and open-shift broadcast emails omitting medical/excused attribution.
- **Implementation Notes (Synced Pre-Review):**
  - **Schema & Migration (`0004_driver_rankings_and_excused_attendance.py`, `src/database.py`, `src/models.py`):** Deltas-only reversible Alembic migration `0004` (`down_revision="0003_drop_assignment_driver_fk"`, PG `lock_timeout='5s'` / `statement_timeout='30s'`, `NOT VALID` + `VALIDATE CONSTRAINT`) adds the 4 normalized ranking tables (zero cascading FK to `driver_profiles.name`), additive columns/constraints on `driver_profiles` (`hard_min_wkly` backfilled `<= min_wkly`), `solver_configs` (`use_rank_priority_mode`, `weight_tier2_soft_max_excess`, `weight_hard_floor_shortfall`, `weight_soft_min_shortfall`, `weight_rank_priority_bonus`), and `call_out_records`/`tardiness_records` (`is_excused`, `incident_category` parity checks).
  - **Ranking Engine & Async Store (`src/ranking_engine.py`, `src/ranking_store.py`):** Zero-Streamlit pure ranking math (hybrid `percent_0_100` / `fleet_minmax`, neutral `50.0` zero-spread, median imputation, safe formula-escaped CSV I/O including leading-whitespace formula prefixes) paired with fail-closed Manager-only async CRUD, single-session `load_rankings_bundle_db()`, atomic `bulk_upsert_ranking_metrics()` / `apply_driver_ranking_value_changes()`, and `_bg_loop`-safe `compute_live_ranking_snapshots_db()` reading DB schedule blocks/attendance directly without `st.session_state` or nested `run_async()`.
  - **Excused Attendance & Analytics (`src/swap_routes.py`, `src/attendance_service.py`):** Row-locked Manager-only `_execute_update_call_out_excused` (with natural-key upsert fallback for grid-only call-outs) and `_db_update_tardiness_excused` (both bumping `created_at` and resolving conflicting per-shift rows deterministically by latest `(created_at, id)` across both Attendance UI and Ranking Store), `list_scheduled_shifts_for_date` powering the Attendance tab Daily Quick-Log roster sheet, denominator-excluding `attendance_summaries` preserving legacy analytics keys, and Driver `CallOutRecordResponse` redaction (`isExcused=None`, `incidentCategory=None`).
  - **Mid-Cycle Freeze, CP-SAT & Shared Seams (`src/mid_cycle_freeze.py`, `src/solver.py`, `src/serialization.py`, `src/state_persistence.py`, `src/schedule_manager.py`, `src/excel_importer.py`):** Phases A–D rank allocation/grounding cuts, staged lexicographic CP-SAT enforcement in Rank-Prioritized mode (`_solve_rank_priority_lexicographic`: Stage 1 Coverage → Stage 2 Weekend Rest → Stage 3 Tier 2 soft cap / hard floor / soft min / targets / rank / preferences, with explicit timeout `FEASIBLE` status propagation so combined lower-priority terms can never overturn coverage or weekend rest) with 100% Legacy Fair-Share parity when disabled, and `hard_min_wkly`/rank-config propagation across DB upserts, serialization, Excel import, and all 6 solver triggers.
  - **Live Board Quick-Log, Manager UI Tabs & Draft Visuals (`src/board_actions.py`, `src/ui/interactive_board/`, `src/ui/board_dialogs.py`, `src/ui/master_board.py`, `src/ui/rankings_tab.py`, `src/ui/callout_stats_tab.py`, `src/ui/control_panel_tab.py`, `src/ui/availability_rules_tab.py`, `src/ui/draft_sandbox_tab.py`, `src/ui/sidebar.py`, `src/ui/components.py`, `src/auth.py`):** `canQuickLogAttendance` gated strictly to Manager Live healthy boards (disabled while drag edits are staged; `False` for Driver/Draft/Past), `attendance_quick_log_dialog` and `callout_stats_tab.py` isolating open-shift email failures from committed call-outs and sending redacted `"Open Shift Coverage Needed"` broadcasts, Manager-only `🏆 Driver Rankings & Priority` tab with per-rerun preview memo (`app.py`, bypassed on solves), Draft Sandbox `cycle_dates`-aware scaled-target previews, editable `Hard Floor` + read-only rank/tier/effective-bounds previews, high-contrast solid-blue `Worked (Same)` vs. dashed slate `OFF` Draft comparison cards with `Removed` strikethrough + legend, comprehensive manager session key scrub on logout and role downgrade (`purge_manager_only_session_keys`), and frontend `jsdom@^27.0.1` (`parse5@8.1.1`) clearing `GHSA-wp8c-jm64-5g84`.
- **Decision Sub-Items (`D-013a` confirmed by owner 2026-12-21; `D-013b`–`D-013d` defaults active):**
  - **`D-013a` Tier 2 `eff_max_wkly` Cap Under Fleet Shortage *(Confirmed by owner 2026-12-21)*:** Maximize vehicle utilization first. Keep `max(base_max_wkly, locked_w)` as the hard CP-SAT weekly ceiling and enforce Tier 2's `eff_max_wkly` as a **strong soft cap (`-180_000` per excess shift)** strictly below vehicle coverage (`-10_000_000`) and weekend rest (`-250_000`), and strictly above Hard Floor (`-80_000`), soft `eff_min` (`-35_000`), and rank/target terms. Tier 2 drivers stay capped at `eff_max_wkly` whenever Tier 1 capacity covers demand, and spill over up to `base_max_wkly` (higher ranks first) only when needed to avoid leaving vehicles `OPEN (Unfilled)` or breaking weekend rest; Pass 2 Fill-In covers any seats still open beyond fleet `base_max_wkly`.
  - **`D-013b` Phase C Surplus & Phase D Grounding Cut Distribution:** Strict waterfall by `final_shift_rank` (Rank `#1` fills to `eff_max_wkly` first; Rank `#N` absorbs grounding cuts down to `hard_min_wkly` first, then under-floor only in emergency).
  - **`D-013c` Manual Override Scope & Dual Enable Flag Precedence:** Manual rank pins `final_shift_rank` only (does not alter `tier` or Tier 2 `effective_min/max`); effective ranking mode is `config.use_rank_priority_mode and policy.enabled and bool(ranking_snapshots)` so Draft Sandbox can A/B compare ON vs. OFF; `policy.enabled` defaults `True` post-migration with a Rankings-tab banner prompting review of legacy `is_excused=False` records.
  - **`D-013d` Ranking Lookback Cutoff (`include_future_cycle_days`):** Rankings evaluate completed/current shifts strictly through `get_hub_today()` in `America/Los_Angeles` (`include_future_cycle_days=False`) so unworked future cycle days never inflate `effective_scheduled` or end new-driver grace early.

## `D-014` Driver performance scorecards, Samsara imports and ranking inputs

**Status** Accepted design by owner, 2026-12-23. Implementation and release acceptance remain pending. [Full decision record](PERFORMANCE_SCORECARDS_HANDOFF.md) §3 and the preview addendum below govern. Preserve D-001 through D-013 and their histories.

| Decision | Policy and reason |
|---|---|
| D-014a | Use one manager Performance & Rankings tab with five views, shortcuts within two clicks and reciprocal links to intact attendance workflows. Keep nine tabs. |
| D-014b | Manager-only server authorization on all new data and actions, including the employee-facing print path. Prevent disclosure through payloads, alternate views, exports and retained sessions. |
| D-014c | Preserve attendance priority, solver behavior, pins and existing rankings by default. After explicit current comparison and activation, use capped drive, verified punctuality and verified pooled speed at 50/30/20, optional target and incomplete metrics at zero. No availability. |
| D-014d | Prefer complete tracked denominators. Allow only reconciled matching-period CSV 1 driver percentages as a labeled bridge. Omit unverified/undersampled metrics and renormalize per driver, neutral 50 if none. |
| D-014e | Incomplete duty excludes duty only. Short shifts retain raw credit, use explicit exceptions for adjusted numbers, and incur no duplicate default penalty. |
| D-014f | Roster for current filters, actual PT shift start for delay and archived fallback. Only the first in-range departure per half-day qualifies. Garage segments cannot establish tardiness. |
| D-014g | Extend existing ledgers with optional timing details. Record exceptions once with independent exclusions, excused operational defaults, immutable audit and raw-to-adjusted explanations. |
| D-014h | Header-based multi-file import. CSV 2 is authoritative. Require deliberate identity resolution, never create active drivers, strip addresses, preserve revisions and reverse only owned changes. |
| D-014i | Protect confidential coaching notes, freeze review and ranking history, and produce strictly redacted, self-contained one-on-one HTML. |

### D-014h owner addendum · Preview deviations

- **Red · Fix Required.** Block missing or unrecognized required headers, corrupt rows with exact row and field, unresolved ambiguity or shift-bearing drivers without a Map, Archived or Skip decision.
- **Yellow · Review & Acknowledge.** Require explicit confirmation for historical changes with before/after, material CSV 1/3 mismatches with expected/computed/delta, or missing speed-tracked denominators. CSV 2 wins. Acknowledgement does not validate a mismatched driver summary.
- **Green / Blue · Handled Automatically.** No extra action for reordered or optional columns, duplicate/unchanged overlap, minor ±1–2 minute or ±0.02% rounding drift, blank on/off-duty fields affecting duty average only, or zero-shift deactivated summaries defaulted to Skip.

Apply the strongest outstanding tier on the server. Bind acknowledgement to the reviewed inputs and changes. See the [roadmap](ROADMAP.md) for executable tolerance boundaries, transaction proofs and the explicit distinction between design approval and release.

### `D-014` Implementation Notes
- **Schema & Migration:** Implemented in [alembic/versions/0005_driver_performance_scorecards.py](../alembic/versions/0005_driver_performance_scorecards.py) (`revision = "0005_driver_scorecards"`, `down_revision = "0004_driver_rankings_and_excused"`), adding 12 normalized tables and additive columns/checks on `ranking_policy_configs`, `call_out_records`, and `tardiness_records`.
- **Lower Shared Store Seam:** [src/schedule_ledger_store.py](../src/schedule_ledger_store.py) provides same-session schedule metadata decoding and attendance ledger loaders below both `src/ranking_store.py` and `src/performance_store.py`.
- **Operator & Architecture Documentation:** See [SCORECARD_MANAGER_GUIDE.md](SCORECARD_MANAGER_GUIDE.md) and [SCORECARD_ARCHITECTURE.md](SCORECARD_ARCHITECTURE.md).
