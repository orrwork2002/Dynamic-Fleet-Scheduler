# Interactive Schedule Board — Micro-Task Roadmap

Milestone: **Option 2 — Custom React/TypeScript Bidirectional Schedule Board** delivering Driver tap-to-pick-up on the Live Master Schedule and Manager drag-and-drop editing on both the Draft Sandbox and Live Published Schedule.

## Acceptance Checks
- **A1:** Unauthenticated sessions see only the entry passcode gate, Driver payloads never leak masked call-out names or removed drivers (`D-003`), and Past Schedules stays strictly read-only — *Try:* inspect serialized Driver vs. Manager board payloads and open the Past Schedules tab in Manager Mode.
- **A2:** Tapping `★ OPEN SHIFT` or `★ OPEN SEAT` (and never masked `CALLED OUT` cells) on the Live Master Board in Driver Mode opens a PIN-gated confirmation modal (with driver selector when PIN is not yet unlocked) showing live availability, 2-crew qualification, and 6-day streak badges, submits a `Pending` Swap Portal request cleanly without duplicate rerun writes, and notifies Dispatch Managers (`D-009`) — *Try:* unlock Driver Mode, verify masked `CALLED OUT` cells are non-tappable, tap an open shift, verify PIN, and confirm the new request appears in Swap Portal.
- **A3:** Dispatch Managers can drag-and-drop drivers across vans/shifts or from the Driver Roster in Draft Sandbox (including 2-crew Seat 1 / Seat 2 targeting), see live green/red/frozen guardrail feedback, Undo locally, and save the batch atomically to PostgreSQL (`id=2`) — *Try:* drag 2 shifts in Draft Sandbox, Undo 1, click Save, and reload the page.
- **A4:** Dispatch Managers can toggle `"✏️ Edit Live Schedule"` on the Live Master Board, stage drag-and-drop moves/swaps (including dropping a replacement driver directly onto a `CALLED OUT` cell to backfill it while preserving the 60-day call-out ledger), review affected drivers in a diff modal with optional email notification, and commit atomically across primary (`id=1` + `AssignmentRecordORM`) and stacked blocks (`id=3`) (`D-010`) — *Try:* toggle live edit mode, swap two drivers and backfill a `CALLED OUT` cell, apply, and verify Master Board, Individual Schedules, and Call-Out Stats.
- **A5:** Stale live or draft batch commits fail closed with a reload banner (`BoardConflictError`) and zero partial writes when a concurrent swap/pickup changed the schedule, and all interactive pickup/edit controls lock out while `db_read_error` is active — *Try:* simulate a concurrent schedule update before clicking Apply and verify no overwrite occurs.
- **A6:** Narrow/mobile viewports support clean Driver tap-to-claim and Manager tap-source → tap-target fallback (`D-012`), and missing frontend bundle assets degrade gracefully to the existing static HTML board (`D-011`) — *Try:* test tap-source → tap-target in a 390px viewport and verify fallback when `frontend/build/` is absent.
- **A7:** Server-side RBAC enforces allowed and denied paths for Unauthenticated, Driver, and Dispatch Manager across board payload generation, tap-pickup submission, draft batch commit, and live batch commit, including stale `passcode_version`/`pin_version` rejection — *Try:* run `run_checks.py` on `src/board_actions.py`, `src/ui/master_board.py`, and their test suites.
- **A8:** Full Python (`run_checks.py --full-suite --security --format-check`) and TypeScript (`run_ts_checks.py --full-suite --security --format-check --build`), `_evidence.py check`, and CI workflow pass cleanly on the feature branch — *Try:* run both runners + `_evidence.py check` and inspect `.github/workflows/ci.yml`.

## Access Control & Roles Matrix
Every protected entry point must have **allowed + denied** automated tests per role:

| Role | Board Payload Read | Tap Open Shift Pickup | Draft Drag-and-Drop Commit | Live Drag-and-Drop Commit |
|---|---|---|---|---|
| **Unauthenticated** | Denied (`AuthorizationError`) | Denied (`AuthorizationError`) | Denied (`AuthorizationError`) | Denied (`AuthorizationError`) |
| **Driver** *(passcode + PIN)* | Allowed (`D-003` redacted, `read_only`/`driver_pickup` only) | Allowed for own verified PIN (denied without PIN or stale `pin_version`) | Denied (`AuthorizationError`) | Denied (`AuthorizationError`) |
| **Dispatch Manager** | Allowed (full attribution, active + preserved drivers) | Allowed (can submit on behalf of selected driver or view) | Allowed (`require_manager`, `id=2` locked) | Allowed (`require_manager`, `id=1`/`id=3` locked + revision check) |

## Upfront Module Boundaries
- `src/board_actions.py` *(new — pure Python, zero `streamlit`)*: Role-safe board JSON payload builder, per-driver eligibility/guardrail matrix, server-side batch edit validator, transactional draft/live DB commit + version-read helpers, and tap-pickup preview/submit orchestration.
- `src/ui/interactive_board/frontend/` *(new — Vite + React 18 + TS 5 + `@dnd-kit/core` + Biome)*: Bidirectional custom Streamlit component rendering `read_only`, `driver_pickup`, and `manager_edit` boards with live guardrail hints, Undo staging bar, and touch fallback; builds to `src/ui/interactive_board/frontend/build/`.
- `src/ui/interactive_board/__init__.py` *(new — thin Streamlit wrapper)*: Declares the custom component against `frontend/build/`, deduplicates events via monotonic `event_id`, and falls back to static HTML when built assets are absent.
- `src/ui/board_dialogs.py` *(new — Streamlit dialog UI)*: Driver PIN–gated tap-pickup confirmation modal (reusing `_render_driver_pin_gate` and `_check_swap_submission_rate_limit`) and Manager live-edit diff review + optional email notification modal.
- `src/ui/master_board.py`, `src/ui/draft_sandbox_tab.py`, `app.py` *(edited — thin wiring only)*: Pass explicit `board_mode` and wire component events to `src/board_actions.py` and `src/ui/board_dialogs.py`.

## Audit Coverage & Seam Grep Summary
- Audited `_render_master_schedule_section` callers (`Select-String`): 4 prod call sites (`app.py:210`, `app.py:249`, `src/ui/draft_sandbox_tab.py:1753`, `src/ui/past_schedules_tab.py:264`; def `src/ui/master_board.py:411`); 23 test call/patch references across 6 test files (`test_availability_and_callout_ui.py`, `test_draft_and_master_ui.py`, `test_driver_removal_preservation.py`, `test_schedule_highlights.py`, `test_ui_auth_gate.py`, `test_ui_caching.py`).
- Audited live & draft persistence seams (`src/state_persistence.py:150,379,797,849,958`, `src/schedule_manager.py:587,650`, `src/swap_routes.py:2014`): confirmed `AssignmentRecordORM` + `ActiveScheduleMetadataORM(id=1)` dual sync, `id=3` stacked blocks, `get_published_schedule_version_token`, and `D-008` canonical lock ordering.
- Audited auth, swap rate-limit & PIN seams (`src/auth.py:433,460,502`, `src/ui/swap_portal_tab.py:218,244`, `src/ui/individual_schedule.py:175`): confirmed reusable `require_passcode`, `require_driver_pin`, `require_manager`, `_check_swap_submission_rate_limit`, `_record_swap_submission`, and `_render_driver_pin_gate`; verified local toolchain (Streamlit `1.68.0` supporting `@st.dialog`, Node `v26.14.0`, npm `11.21.3`, ruff `0.17.6`, mypy `2.4.1`, pytest `9.2.0`).
- Audited legacy formatting debt (`ruff format --check` on 63 tracked `.py` files): 56 of 63 tracked `.py` files (including `app.py` with UTF-8 BOM, `src/ui/master_board.py`, `src/ui/draft_sandbox_tab.py`, and `tests/test_draft_and_master_ui.py`) fail `ruff format --check` pre-existing → Chat 3A lands dedicated `ruff format` prep commits on touched legacy `.py` files before behavioral edits (`AGENTS.md` §5.2), and Chat 3B updates `pyproject.toml`/`requirements.txt` only after branch-changed `.py` files exist so Stage 2 targets only those formatted files (not the whole repo).
- Audited stack runners, receipts & evidence (`verify-python-build/SKILL.md`, `verify-ts-build/SKILL.md`, `_receipt.py`, `_evidence.py`): Vite emits into `src/ui/interactive_board/frontend/build/` (auto-skipped by `_receipt.py`/`run_ts_checks.py`, tracked in git via anchored `/build/`); `run_ts_checks.py` runs from `src/ui/interactive_board/frontend/` with relative targets and requires runtime-importing tests (`import type` does not count); every Stage 2 `_evidence.py check` once both stacks have branch changes runs both `run_checks.py` and `run_ts_checks.py` on the final code/config state.
- Unread prod files (out of scope for interactive board): `src/solver.py`, `src/excel_exporter.py`, `src/excel_importer.py`, `src/calendar_export.py`, `src/gemini_swap_assistant.py`.

---

## Wave 1: Branch Setup & Server-Side Board Services (Sequential — 2 chats)

### Chat 1A: Branch Setup, `.gitignore` Hygiene & Baseline Check
**Model:** Gemini 4 Hydrogen (Medium) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Create branch `feat/interactive-schedule-board` from `main`, then execute Wave 1 / Task 1 from docs/ROADMAP.md following docs/INVARIANTS.md and docs/HANDOFF.md.
Run Stage 1 and commit each concern. At handoff, run Stage 2 (`--full-suite`) and `_evidence.py check` if this chat closes the milestone or delivers a high-risk/high-importance change, planned or discovered. Use `--reuse-stage2` only for inputs covered by the evidence. Record results in docs/HANDOFF.md and commit.
```

#### Task 1: [isolated] Branch Setup, `.gitignore` Anchoring & Baseline Check
- **Model:** Gemini 4 Hydrogen (Medium) — branch creation, `.gitignore` config, and baseline runner check
- **Files:** [.gitignore](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/.gitignore) *(edit — anchor /build/ and ignore frontend node_modules)*
- **Serves:** A8
- **Outcome & Guardrails:** Cuts `feat/interactive-schedule-board` from `main`, anchors `/build/` in `.gitignore` so `src/ui/interactive_board/frontend/build/` is trackable (`D-011`) while ignoring `node_modules/`, and verifies a green Python baseline via `run_checks.py`; follows `docs/INVARIANTS.md`.
- **Verification:** `python -B "$HOME/repos/agy-config/dev-kit/skills/micro-task-planner/scripts/validate_roadmap.py" docs/ROADMAP.md`, `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security`, and `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`.

---

### Chat 1B: Server-Side Board Payload, Batch Edits & Tap-Pickup Services
**Model:** Gemini 4 Neon (Medium) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 1 / Tasks 2–4 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run Stage 1 and commit each concern. At handoff, run Stage 2 (`--full-suite`) and `_evidence.py check` if this chat closes the milestone or delivers a high-risk/high-importance change, planned or discovered. Use `--reuse-stage2` only for inputs covered by the evidence. Record results in @docs/HANDOFF.md and commit.
```

#### Task 2: Role-Safe Board Payload Builder & Guardrail Hint Matrix
- **Model:** Gemini 4 Neon (Medium) — auth/RBAC boundary and `D-003` redaction contract
- **Files:** [src/board_actions.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/board_actions.py) *(create — role-safe payload serializer and guardrail hints)*, [tests/test_board_actions.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_board_actions.py) *(create — payload redaction and RBAC tests)*
- **Serves:** A1, A7
- **Outcome & Guardrails:** Serializes `ScheduleResult` blocks into typed JSON with per-driver PTO/2-crew/streak hints and frozen/grounded flags, enforcing `require_passcode`, `D-003` call-out masking, and active-roster filtering for Drivers with zero `streamlit` imports; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_board_actions.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/board_actions.py tests/test_board_actions.py`.

#### Task 3: Server-Side Batch Edit Validator & Atomic Draft/Live DB Commits
- **Model:** Gemini 4 Neon (Medium) — transactional `D-008` row locking, `AssignmentRecordORM` sync, and optimistic concurrency
- **Files:** [src/board_actions.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/board_actions.py) *(edit — edit validation, version probes, and atomic draft/live commits)*, [tests/test_board_actions.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_board_actions.py) *(edit — draft, primary/stacked live, RBAC, and conflict tests)*
- **Serves:** A3, A4, A5, A7
- **Outcome & Guardrails:** Validates move/swap/assign/open edits (blocking frozen/grounded cells, allowing backfill drops onto non-draggable `CALLED OUT` cells preserving `CallOutRecordORM` per `D-010`), exposes version probes, and commits draft (`id=2`) or live (`id=1`/`id=3`) in `D-008` lock order raising `BoardConflictError` on stale version; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_board_actions.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/board_actions.py tests/test_board_actions.py tests/test_role_enforcement.py tests/test_state_persistence.py` (Stage 2 runs at Chat 1B handoff in Task 4).

#### Task 4: Driver Tap-to-Pick-Up Preview & Submission Orchestration
- **Model:** Gemini 4 Neon (Medium) — Driver PIN/passcode version re-checks and swap conflict handling
- **Files:** [src/board_actions.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/board_actions.py) *(edit — tap-pickup preview and submit orchestration)*, [tests/test_board_actions.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_board_actions.py) *(edit — tap-pickup allowed, denied, and conflict tests)*
- **Serves:** A2, A5, A7
- **Outcome & Guardrails:** Computes live eligibility/2-crew/streak preview for a tapped `OPEN` shift (rejecting non-open or `CALLED OUT` cells per `D-009`) and delegates `Pending` submission to `_execute_swap_submit`, enforcing `require_driver_pin`, DB `passcode_version`/`pin_version` checks, and `SwapConflictError` handling; follows `docs/INVARIANTS.md`.
- **Verification:** Stage 2 (persisted schedule mutations, RBAC & swap contract seams) — Red: `run_checks.py --expect-red tests/test_board_actions.py`; Green Stage 2: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check src/board_actions.py tests/test_board_actions.py` and `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`.
- **Handoff:** All server-side interactive board services pass Stage 2 (`--full-suite`) and `_evidence.py check` with allowed/denied RBAC and conflict tests green.

---

## Wave 2: Custom React/TypeScript Streamlit Component (Sequential — 2 chats)

### Chat 2A: Frontend Toolchain & Package Scaffold
**Model:** Gemini 4 Hydrogen (High) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 2 / Task 5 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run Stage 1 and commit each concern. At handoff, run Stage 2 (`--full-suite`) and `_evidence.py check` if this chat closes the milestone or delivers a high-risk/high-importance change, planned or discovered. Use `--reuse-stage2` only for inputs covered by the evidence. Record results in @docs/HANDOFF.md and commit.
```

#### Task 5: [isolated] Scaffold Vite + React + TypeScript + Biome Component Toolchain
- **Model:** Gemini 4 Hydrogen (High) — isolated frontend manifest, Biome linter, Vitest, and Vite scaffold
- **Files:** [src/ui/interactive_board/frontend/package.json](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/package.json) *(create — React 18, TS 5, dnd-kit, streamlit-component-lib, Biome, Vitest)*, [src/ui/interactive_board/frontend/tsconfig.json](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/tsconfig.json) *(create — strict TypeScript 5 config)*, [src/ui/interactive_board/frontend/vite.config.ts](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/vite.config.ts) *(create — relative base build into ./build and jsdom Vitest config)*, [src/ui/interactive_board/frontend/biome.json](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/biome.json) *(create — Biome lint and format config ignoring build/)*, [src/ui/interactive_board/frontend/index.html](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/index.html) *(create — component HTML entrypoint)*, [src/ui/interactive_board/frontend/src/main.tsx](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/main.tsx) *(create — minimal tested mount entrypoint)*, [src/ui/interactive_board/frontend/src/main.test.tsx](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/main.test.tsx) *(create — runtime-importing smoke test for main.tsx)*
- **Serves:** A8
- **Outcome & Guardrails:** Establishes strict TypeScript 5 + Vite + Biome + Vitest toolchain with committed `package-lock.json` outputting relative-path bundles into `src/ui/interactive_board/frontend/build/` (`D-011`) and passing `run_ts_checks.py` cleanly; follows `docs/INVARIANTS.md`.
- **Verification:** Stage 1 (isolated new subproject scaffold; Wave 2 dual-stack Stage 2 runs at Chat 2B handoff) — from `src/ui/interactive_board/frontend/`: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-ts-build/scripts/run_ts_checks.py" --security --format-check --build src/main.tsx src/main.test.tsx`.

---

### Chat 2B: Interactive Board Frontend & Python Component Wrapper
**Model:** Gemini 4 Hydrogen (High) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 2 / Tasks 6–8 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run Stage 1 and commit each concern. At handoff, run Stage 2 (`--full-suite`) and `_evidence.py check` if this chat closes the milestone or delivers a high-risk/high-importance change, planned or discovered. Use `--reuse-stage2` only for inputs covered by the evidence. Record results in @docs/HANDOFF.md and commit.
```

#### Task 6: Frontend Runtime Types, Guardrail Preview Evaluator & Undo Staging Reducer
- **Model:** Gemini 4 Hydrogen (High) — spec-driven TypeScript domain logic and Vitest tests
- **Files:** [src/ui/interactive_board/frontend/src/types.ts](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/types.ts) *(create — payload/event types and runtime type guards)*, [src/ui/interactive_board/frontend/src/guardrails.ts](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/guardrails.ts) *(create — live drop-target hints and undo/redo staging reducer)*, [src/ui/interactive_board/frontend/src/guardrails.test.ts](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/guardrails.test.ts) *(create — runtime-importing unit tests for types, guardrails, and undo)*
- **Serves:** A3, A4, A6
- **Outcome & Guardrails:** Exports runtime contract guards (`isBoardPayload`, `BOARD_MODES`), evaluates drop-target validity (frozen/grounded blocks, `CALLED OUT` cells as non-draggable backfill targets per `D-010`, 2-crew, >6-day streaks), and manages staged move/swap/assign edits with Undo/Discard; follows `docs/INVARIANTS.md`.
- **Verification:** From `src/ui/interactive_board/frontend/`: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-ts-build/scripts/run_ts_checks.py" --format-check src/types.ts src/guardrails.ts src/guardrails.test.ts`.

#### Task 7: Responsive Board Grid, Roster Rail, Drag-and-Drop & Tap-to-Pickup UI
- **Model:** Gemini 4 Hydrogen (High) — React UI component following dark-slate design system
- **Files:** [src/ui/interactive_board/frontend/src/main.tsx](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/main.tsx) *(edit — mount App component)*, [src/ui/interactive_board/frontend/src/App.tsx](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/App.tsx) *(create — Streamlit component bridge and mode orchestration)*, [src/ui/interactive_board/frontend/src/BoardGrid.tsx](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/BoardGrid.tsx) *(create — 7-van grid, 2-crew seats, drag-and-drop, tap-to-pickup, touch fallback)*, [src/ui/interactive_board/frontend/src/DriverRosterRail.tsx](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/DriverRosterRail.tsx) *(create — draggable/tappable driver roster chips for managers)*, [src/ui/interactive_board/frontend/src/styles.css](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/styles.css) *(create — dark-slate theme matching src/ui/styles.py)*, [src/ui/interactive_board/frontend/src/BoardGrid.test.tsx](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/BoardGrid.test.tsx) *(create — runtime-importing UI tests for App, BoardGrid, RosterRail, and touch fallback)*
- **Serves:** A2, A3, A4, A6
- **Outcome & Guardrails:** Renders `read_only`, `driver_pickup` (tappable open shifts), and `manager_edit` (drag-and-drop + tap-source → tap-target fallback per `D-012` + live guardrail highlights + Undo/Save bar) and compiles assets into `src/ui/interactive_board/frontend/build/`; follows `docs/INVARIANTS.md`.
- **Verification:** Stage 1 (per-concern commit; dual-stack Stage 2 runs at Task 8 handoff) — from `src/ui/interactive_board/frontend/`: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-ts-build/scripts/run_ts_checks.py" --format-check --build src/main.tsx src/types.ts src/guardrails.ts src/App.tsx src/BoardGrid.tsx src/DriverRosterRail.tsx src/guardrails.test.ts src/BoardGrid.test.tsx src/main.test.tsx`.

#### Task 8: Streamlit Bidirectional Component Wrapper & Static HTML Fallback
- **Model:** Gemini 4 Hydrogen (High) — thin Python component wrapper and deduplication tests
- **Files:** [src/ui/interactive_board/__init__.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/__init__.py) *(create — component declaration, event_id dedupe, static fallback)*, [tests/test_interactive_board_component.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_interactive_board_component.py) *(create — event dedupe and fallback tests)*
- **Serves:** A1, A2, A6
- **Outcome & Guardrails:** Wraps `declare_component` against `src/ui/interactive_board/frontend/build/` (or `INTERACTIVE_BOARD_DEV_URL`), ignores replayed `event_id` values across Streamlit reruns, and falls back to static HTML when built assets are missing; follows `docs/INVARIANTS.md`.
- **Verification:** Stage 2 (new cross-stack component boundary; run both affected stacks on final Wave 2 state) — Python from repo root: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check src/board_actions.py src/ui/interactive_board/__init__.py tests/test_board_actions.py tests/test_interactive_board_component.py`; TS from `src/ui/interactive_board/frontend/`: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-ts-build/scripts/run_ts_checks.py" --full-suite --security --format-check --build src/main.tsx src/types.ts src/guardrails.ts src/App.tsx src/BoardGrid.tsx src/DriverRosterRail.tsx src/guardrails.test.ts src/BoardGrid.test.tsx src/main.test.tsx`; then `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`.
- **Handoff:** Compiled component bundle in `src/ui/interactive_board/frontend/build/` and Python wrapper pass dual-stack Stage 2 (`run_checks.py` + `run_ts_checks.py`) and `_evidence.py check`.

---

## Wave 3: Streamlit Tab Wiring & CI Parity (Sequential — 2 chats)

### Chat 3A: Modal Flows, Live Master Board & Draft Sandbox Integration
**Model:** Gemini 4 Neon (Medium) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 3 / Tasks 9–11 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run Stage 1 and commit each concern. At handoff, run Stage 2 (`--full-suite`) and `_evidence.py check` if this chat closes the milestone or delivers a high-risk/high-importance change, planned or discovered. Use `--reuse-stage2` only for inputs covered by the evidence. Record results in @docs/HANDOFF.md and commit.
```

#### Task 9: Driver Pickup & Manager Live-Edit Review Dialogs
- **Model:** Gemini 4 Neon (Medium) — Driver PIN gate security boundary, swap rate limiting, and live diff/email review
- **Files:** [src/ui/board_dialogs.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/board_dialogs.py) *(create — tap-pickup PIN modal and live-edit diff/email modal)*, [tests/test_board_dialogs.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_board_dialogs.py) *(create — dialog auth, driver selector, rate-limit, email, and conflict tests)*
- **Serves:** A2, A4, A5, A7
- **Outcome & Guardrails:** Renders the `@st.dialog` open-shift pickup modal (active-roster selector + `_render_driver_pin_gate` when unverified, reusing `_check_swap_submission_rate_limit` / `_record_swap_submission`) and Manager live-edit diff modal (optional affected-driver emails + `BoardConflictError` reload recovery); follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_board_dialogs.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/ui/board_dialogs.py tests/test_board_dialogs.py`.

#### Task 10: Wire Interactive Board into Live Master Schedule (`Driver` & `Manager`)
- **Model:** Gemini 4 Neon (Medium) — multi-role Master Board wiring, live edit lock toggle, stacked blocks, and degraded-DB gating
- **Files:** [src/ui/master_board.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/master_board.py) *(edit — add board_mode, live edit toggle, and per-block event handling)*, [app.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/app.py) *(edit — pass explicit driver_pickup and manager_live_edit board modes)*, [tests/test_interactive_master_board.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_interactive_master_board.py) *(create — role mode, stacked block, Past Schedules read-only, and degraded-DB tests)*
- **Serves:** A1, A2, A4, A5, A7
- **Outcome & Guardrails:** Prep-formats `app.py` (clearing BOM) and `src/ui/master_board.py` first (`AGENTS.md` §5.2), then defaults `_render_master_schedule_section` to `read_only`, wires Driver tap-pickup and Manager `"✏️ Edit Live Schedule"` across primary/stacked blocks (`D-010`), and locks out writes on `db_read_error`; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_interactive_master_board.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" app.py src/ui/master_board.py tests/test_interactive_master_board.py tests/test_ui_auth_gate.py tests/test_schedule_highlights.py` (dual-stack Stage 2 runs at Task 11 handoff).

#### Task 11: Wire Drag-and-Drop into Draft Schedule Sandbox
- **Model:** Gemini 4 Hydrogen (High) — tab wiring following existing Draft Sandbox save and cache invalidation pattern
- **Files:** [src/ui/draft_sandbox_tab.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/draft_sandbox_tab.py) *(edit — pass manager_draft_edit mode and wire batch draft commits)*, [tests/test_draft_and_master_ui.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_draft_and_master_ui.py) *(edit — add draft batch drag-save and conflict tests)*
- **Serves:** A3, A5
- **Outcome & Guardrails:** Prep-formats `src/ui/draft_sandbox_tab.py` and `tests/test_draft_and_master_ui.py` first (`AGENTS.md` §5.2), then enables drag-and-drop batch editing via `commit_draft_board_edits_db`, clears cached `.xlsx` exports, surfaces stale-draft conflicts, and keeps the legacy editor in an expander; follows `docs/INVARIANTS.md`.
- **Verification:** Stage 2 (multi-role UI entry points & live/draft persistence seams; run both affected stacks) — Python from repo root: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check app.py src/board_actions.py src/ui/interactive_board/__init__.py src/ui/board_dialogs.py src/ui/master_board.py src/ui/draft_sandbox_tab.py tests/test_board_actions.py tests/test_interactive_board_component.py tests/test_board_dialogs.py tests/test_interactive_master_board.py tests/test_draft_and_master_ui.py`; TS from `src/ui/interactive_board/frontend/`: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-ts-build/scripts/run_ts_checks.py" --full-suite --security --format-check --build src/main.tsx src/types.ts src/guardrails.ts src/App.tsx src/BoardGrid.tsx src/DriverRosterRail.tsx src/guardrails.test.ts src/BoardGrid.test.tsx src/main.test.tsx`; then `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`.
- **Handoff:** Live Master Board, Draft Sandbox, and Driver tap-to-pickup flows are wired end-to-end and pass dual-stack Stage 2 (`run_checks.py` + `run_ts_checks.py`) and `_evidence.py check`.

---

### Chat 3B: Packaging Metadata, CI Parity & Docs Sync
**Model:** Gemini 4 Hydrogen (Medium) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 3 / Task 12 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run Stage 1 and commit each concern. At handoff, run Stage 2 (`--full-suite`) and `_evidence.py check` if this chat closes the milestone or delivers a high-risk/high-importance change, planned or discovered. Use `--reuse-stage2` only for inputs covered by the evidence. Record results in @docs/HANDOFF.md and commit.
```

#### Task 12: [isolated] Sync Packaging Metadata, Add Frontend CI Job & Update Docs
- **Model:** Gemini 4 Hydrogen (Medium) — packaging metadata, CI workflow YAML, and engineering guide updates
- **Files:** [pyproject.toml](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/pyproject.toml) *(edit — bump streamlit>=1.37.0 and ship frontend/build package-data)*, [requirements.txt](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/requirements.txt) *(edit — sync streamlit>=1.37.0 floor)*, [.github/workflows/ci.yml](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/.github/workflows/ci.yml) *(edit — add Node 22 LTS frontend Biome, typecheck, Vitest, and build parity job)*, [GEMINI.md](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/GEMINI.md) *(edit — document interactive_board directory and frontend verification)*, [src/ui/GEMINI.md](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/GEMINI.md) *(edit — add custom component rules and verification commands)*
- **Serves:** A8
- **Outcome & Guardrails:** Syncs `streamlit>=1.37.0` + `frontend/build/` package-data in `pyproject.toml`/`requirements.txt`, adds a Node 22 LTS CI job verifying Biome, TypeScript, Vitest, and `vite build` parity (`git diff --exit-code src/ui/interactive_board/frontend/build/`), and updates layer guides; follows `docs/INVARIANTS.md`.
- **Verification:** Stage 2 (Python manifest & CI gate change; run both affected stacks) — Python from repo root: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check app.py src/board_actions.py src/ui/interactive_board/__init__.py src/ui/board_dialogs.py src/ui/master_board.py src/ui/draft_sandbox_tab.py tests/test_board_actions.py tests/test_interactive_board_component.py tests/test_board_dialogs.py tests/test_interactive_master_board.py tests/test_draft_and_master_ui.py`; TS from `src/ui/interactive_board/frontend/`: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-ts-build/scripts/run_ts_checks.py" --full-suite --security --format-check --build src/main.tsx src/types.ts src/guardrails.ts src/App.tsx src/BoardGrid.tsx src/DriverRosterRail.tsx src/guardrails.test.ts src/BoardGrid.test.tsx src/main.test.tsx`; then `git diff --exit-code src/ui/interactive_board/frontend/build/` and `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`.

---

## Wave 4: Verification Gate & Final Adversarial Review (Sequential — 1 chat)

### Chat 4A: Final Read-Only Adversarial Review
**Model:** Gemini 4 Neon (High) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Run read-only adversarial-code-review on commits <base-sha>..<head-sha> using only @docs/ROADMAP.md and @docs/INVARIANTS.md, taking the first-pass diff from `blind_diff.py <base-sha>`; run Stage 2 yourself without `--reuse-stage2`, confirm `_evidence.py check`, and end with Ship/Block.
```

#### Task 13: [isolated] Read-Only Adversarial Code Review & Full-Suite Stage 2 Gate
- **Model:** Gemini 4 Neon (High) — mandatory read-only final review floor and cross-stack Stage 2 gate
- **Files:** None *(read-only adversarial review of full milestone diff)*
- **Outcome & Guardrails:** Audits all milestone commits across RBAC, `D-003` redaction, `D-008` row locking, optimistic concurrency, event idempotency, frontend XSS/safety, and test integrity, executes fresh Python + TypeScript Stage 2 runs without `--reuse-stage2`, and issues an advisory `Ship` or `Block` verdict pending owner `A1`–`A8` sign-off; follows `docs/INVARIANTS.md`.
- **Verification:** Full Stage 2 (milestone final review, no `--reuse-stage2`) — Python from repo root: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check app.py src/board_actions.py src/ui/interactive_board/__init__.py src/ui/board_dialogs.py src/ui/master_board.py src/ui/draft_sandbox_tab.py tests/test_board_actions.py tests/test_interactive_board_component.py tests/test_board_dialogs.py tests/test_interactive_master_board.py tests/test_draft_and_master_ui.py`; TS from `src/ui/interactive_board/frontend/`: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-ts-build/scripts/run_ts_checks.py" --full-suite --security --format-check --build src/main.tsx src/types.ts src/guardrails.ts src/App.tsx src/BoardGrid.tsx src/DriverRosterRail.tsx src/guardrails.test.ts src/BoardGrid.test.tsx src/main.test.tsx`; then `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check` + owner walkthrough of `A1`–`A8` logged in `docs/HANDOFF.md`.

---

## Wave Execution & Fresh-Chat Map

| Wave / Chat | Tasks | Mode | Model | Handoff Boundary |
|---|---|---|---|---|
| Wave 1 / Chat 1A | Task 1 | isolated chat | Gemini 4 Hydrogen (Medium) | Stage 1 (branch + `.gitignore` + roadmap valid + baseline green) |
| Wave 1 / Chat 1B | Tasks 2–4 | batched chat | Gemini 4 Neon (Medium) | Stage 2 (persisted DB commits & RBAC contracts) |
| Wave 2 / Chat 2A | Task 5 | isolated chat | Gemini 4 Hydrogen (High) | Stage 1 (isolated TS scaffold + Biome + Vitest + build green) |
| Wave 2 / Chat 2B | Tasks 6–8 | batched chat | Gemini 4 Hydrogen (High) | Stage 2 (cross-stack TS bundle + Python wrapper; both stacks green) |
| Wave 3 / Chat 3A | Tasks 9–11 | batched chat | Gemini 4 Neon (Medium) | Stage 2 (multi-role UI & live/draft persistence; both stacks green) |
| Wave 3 / Chat 3B | Task 12 | isolated chat | Gemini 4 Hydrogen (Medium) | Stage 2 (Python manifest + CI YAML + bundle parity; both stacks green) |
| Wave 4 / Chat 4A | Task 13 | isolated chat | Gemini 4 Neon (High) | Stage 2 (milestone final review, no `--reuse-stage2`; both stacks green) |
