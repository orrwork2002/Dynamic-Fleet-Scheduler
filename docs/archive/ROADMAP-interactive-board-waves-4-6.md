# Interactive Schedule Board — Micro-Task Roadmap

Milestone: **Option 2 — Custom React/TypeScript Bidirectional Schedule Board** delivering Driver tap-to-pick-up on the Live Master Schedule and Manager drag-and-drop editing on both the Draft Sandbox and Live Published Schedule.

> Completed Waves 1–3 (`Tasks 1–12`, `36e3c3f..47c77ac`) are archived in [ROADMAP-interactive-board-waves-1-3.md](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/docs/archive/ROADMAP-interactive-board-waves-1-3.md). Active waves below remediate the Wave 4 adversarial audit **Block** on `47c77acbd2f3` (`.git/agy-review-47c77acbd2f3.md`).

## Acceptance Checks
- **A1:** Unauthenticated sessions see only the entry passcode gate, Driver payloads never leak masked call-out names or removed drivers (`D-003`), and Past Schedules stays strictly read-only — *Try:* inspect serialized Driver vs. Manager board payloads and open the Past Schedules tab in Manager Mode.
- **A2:** Tapping `★ OPEN SHIFT` or `★ OPEN SEAT` (and never masked `CALLED OUT` cells) on the Live Master Board in Driver Mode opens a PIN-gated confirmation modal (with driver selector when PIN is not yet unlocked) showing live availability, 2-crew qualification, and 6-day streak badges, submits a `Pending` Swap Portal request cleanly without duplicate rerun writes, and notifies Dispatch Managers (`D-009`) — *Try:* unlock Driver Mode, verify masked `CALLED OUT` cells are non-tappable, tap an open shift, verify PIN, and confirm the new request appears in Swap Portal.
- **A3:** Dispatch Managers can drag-and-drop drivers across vans/shifts or from the Driver Roster in Draft Sandbox (including 2-crew Seat 1 / Seat 2 targeting), see live green/red/frozen guardrail feedback, Undo locally, and save the batch atomically to PostgreSQL (`id=2`) — *Try:* drag 2 shifts in Draft Sandbox, Undo 1, click Save, and reload the page.
- **A4:** Dispatch Managers can toggle `"✏️ Edit Live Schedule"` on the Live Master Board, stage drag-and-drop moves/swaps (including dropping a replacement driver directly onto a `CALLED OUT` cell to backfill it while preserving the 60-day call-out ledger), review affected drivers in a diff modal with optional email notification, and commit atomically across primary (`id=1` + `AssignmentRecordORM`) and stacked blocks (`id=3`) (`D-010`) — *Try:* toggle live edit mode, swap two drivers and backfill a `CALLED OUT` cell, apply, and verify Master Board, Individual Schedules, and Call-Out Stats.
- **A5:** Stale live or draft batch commits fail closed with a reload banner (`BoardConflictError`) and working `"🔄 Reload Latest ..."` recovery with zero partial writes when a concurrent swap/pickup changed the schedule, and all interactive pickup/edit controls lock out while `db_read_error` is active — *Try:* simulate a concurrent schedule update before clicking Apply/Save and click `"🔄 Reload Latest ..."` to verify no overwrite occurs and state refreshes.
- **A6:** Narrow/mobile viewports support clean Driver tap-to-claim and Manager tap-source → tap-target fallback (`D-012`), Week 1 / Week 2 roster counts stay accurate against 14-day targets, and missing frontend bundle assets degrade gracefully to the existing static HTML board (`D-011`) — *Try:* test tap-source → tap-target in a 390px viewport, toggle Week 1 filter, and verify fallback when `frontend/build/` is absent.
- **A7:** Server-side RBAC enforces allowed and denied paths for Unauthenticated, Driver, and Dispatch Manager across board payload generation, tap-pickup submission, draft batch commit, and live batch commit, including stale `passcode_version`/`pin_version` rejection and manager-only draft token isolation — *Try:* run `run_checks.py` on `src/board_actions.py`, `src/state_persistence.py`, `src/ui/master_board.py`, and their test suites.
- **A8:** Full Python (`run_checks.py --full-suite --security --format-check`), TypeScript (`run_ts_checks.py --full-suite --security --build --audit` + `npm run format:check`), bundle parity (`git diff --exit-code src/ui/interactive_board/frontend/build/`), `_evidence.py check`, and CI workflow pass cleanly on the feature branch — *Try:* run both runners + `_evidence.py check` and inspect `.github/workflows/ci.yml`.

## Access Control & Roles Matrix
Every protected entry point must have **allowed + denied** automated tests per role:

| Role | Board Payload Read | Tap Open Shift Pickup | Draft Drag-and-Drop Commit | Live Drag-and-Drop Commit |
|---|---|---|---|---|
| **Unauthenticated** | Denied (`AuthorizationError`) | Denied (`AuthorizationError`) | Denied (`AuthorizationError`) | Denied (`AuthorizationError`) |
| **Driver** *(passcode + PIN)* | Allowed (`D-003` redacted, `read_only`/`driver_pickup` only; zero draft token leak) | Allowed for own verified PIN (denied without PIN or stale `pin_version`) | Denied (`AuthorizationError`) | Denied (`AuthorizationError`) |
| **Dispatch Manager** | Allowed (full attribution, active + preserved drivers) | Allowed (can submit on behalf of selected driver or view) | Allowed (`require_manager`, `id=2` locked + snapshot `saved_at` check) | Allowed (`require_manager`, `id=1`/`id=3` locked + snapshot token check) |

## Upfront Module Boundaries
- `src/state_persistence.py`, `src/schedule_manager.py`, `src/auth.py` *(edited — draft snapshot token hydration & logout purge)*: Emit manager-only `__draft_schedule_saved_at__` alongside `draft_payload` during DB hydration, mirror `_published_schedule_sync_token` in session state, and purge `_draft_schedule_saved_at` on logout/lock.
- `src/ui/master_board.py`, `src/ui/draft_sandbox_tab.py`, `src/ui/board_dialogs.py` *(edited — concurrency binding, conflict banners, notice scoping & dialog lifecycle)*: Bind hydrated snapshot tokens, auto-sync stale Manager sessions on `"✏️ Edit Live Schedule"` toggle-ON with notice, persist conflict banners across reruns for working Reload buttons, scope flash notices by `key_prefix`, prevent stuck `PENDING_*` reopen/double-dialog crashes, and parse `_send_hub_email_notification` delivery status.
- `src/board_actions.py`, `src/ui/interactive_board/frontend/src/{types.ts,guardrails.ts,App.tsx}` *(edited — explicit `editTarget` contract & week-filtered shift counts)*: Carry explicit `editTarget` (`"live"` | `"draft"`) instead of overloading `isPrimary`, compute roster shift counts via full-cycle baseline + staged delta, and rebuild committed `src/ui/interactive_board/frontend/build/` (`D-011`).

## Audit Coverage & Seam Grep Summary
- Confirmed all 9 findings from `.git/agy-review-47c77acbd2f3.md` (`47c77acbd2f3`, **Block**): Blocking #1 (`src/ui/draft_sandbox_tab.py:806-811,2133-2166`), Blocking #2 (`src/ui/master_board.py:789-808`), High #1 (`src/ui/board_dialogs.py:290-322,452-481`, `src/ui/draft_sandbox_tab.py:825-837`), High #2 (`src/ui/master_board.py:675-677`, `src/ui/board_dialogs.py:515-518`, `src/ui/draft_sandbox_tab.py:860`), High #3 (`src/ui/master_board.py:581-651,876-911`), High #4 (`tests/test_board_dialogs.py:393-399,475-490,586-591`, `tests/test_draft_and_master_ui.py:1370-1406`), Medium #1 (`src/ui/board_dialogs.py:505-506` vs. `src/email_service.py:626-720`), Medium #2 (`App.tsx:181`, `DriverRosterRail.tsx:40-41`), Nit #1 (`master_board.py:706`, `App.tsx:399-401`).
- Audited draft write/clear & logout seams (`Select-String` across `src/` and `src/ui/`): all 9 draft mutation paths in `src/ui/draft_sandbox_tab.py` (`835,859,956,993,1214,1473,1587,1664,2073`) call `_refresh_session_cache_from_db()`; session purge happens in both `src/schedule_manager.py:173` (`_clear_manager_only_session_state`) and `src/auth.py:561` (`logout_manager`) — both are included in Task 14.
- Audited `build_board_payload` & dialog callers: 1 prod caller of `build_board_payload` (`src/ui/master_board.py:558`, plus async wrapper `src/board_actions.py:568`); 1 prod caller of `open_shift_pickup_dialog` / `live_edit_review_dialog` (`src/ui/master_board.py:589-642`).
- Audited legacy format debt (`ruff format --check`): `src/state_persistence.py`, `src/schedule_manager.py`, `src/auth.py`, `tests/test_state_persistence.py`, and `tests/test_auth.py` fail pre-existing formatting → Chat 5A lands a dedicated `ruff format` prep commit on those 5 files before behavioral changes (`AGENTS.md` §5.2). `src/board_actions.py`, `src/ui/{master_board,draft_sandbox_tab,board_dialogs}.py`, and `tests/{test_board_actions,test_board_dialogs,test_draft_and_master_ui,test_interactive_master_board}.py` already pass `ruff format --check`.
- Audited Biome v2 tooling note: `run_ts_checks.py --format-check` rejects `--check` under Biome v2, so TS verification runs `npm run format:check` alongside `run_ts_checks.py --full-suite --security --build --audit` and `git diff --exit-code src/ui/interactive_board/frontend/build/`.
- Accepted milestone UX choice (`2026-12-10`): On Blocking #2, toggling `"✏️ Edit Live Schedule"` ON when PostgreSQL advanced past `_published_schedule_sync_token` auto-syncs session state from DB with a refresh notice before enabling live edits; concurrent DB changes occurring *after* toggle-ON still fail closed with `BoardConflictError`.
- Unread prod files (out of scope for remediation): `src/solver.py`, `src/excel_exporter.py`, `src/excel_importer.py`, `src/calendar_export.py`, `src/gemini_swap_assistant.py`.

---

## Wave 1: Branch Setup & Server-Side Board Services *(Done — archived in `docs/archive/ROADMAP-interactive-board-waves-1-3.md`)*
#### Task 1: Branch Setup, `.gitignore` Anchoring & Baseline Check *(Done — `36e3c3f`)*
#### Task 2: Role-Safe Board Payload Builder & Guardrail Hint Matrix *(Done — `d2805b5`, `2936fb6`)*
#### Task 3: Server-Side Batch Edit Validator & Atomic Draft/Live DB Commits *(Done — `50b3f8c`, `2936fb6`)*
#### Task 4: Driver Tap-to-Pick-Up Preview & Submission Orchestration *(Done — `9ea6c68`, `429ff9a`)*

## Wave 2: Custom React/TypeScript Streamlit Component *(Done — archived in `docs/archive/ROADMAP-interactive-board-waves-1-3.md`)*
#### Task 5: Scaffold Vite + React + TypeScript + Biome Component Toolchain *(Done — `33fd44c`)*
#### Task 6: Frontend Runtime Types, Guardrail Preview Evaluator & Undo Staging Reducer *(Done — `1dc2c4b`)*
#### Task 7: Responsive Board Grid, Roster Rail, Drag-and-Drop & Tap-to-Pickup UI *(Done — `6c199b0`)*
#### Task 8: Streamlit Bidirectional Component Wrapper & Static HTML Fallback *(Done — `6031030`)*

## Wave 3: Streamlit Tab Wiring & CI Parity *(Done — archived in `docs/archive/ROADMAP-interactive-board-waves-1-3.md`)*
#### Task 9: Driver Pickup & Manager Live-Edit Review Dialogs *(Done — `abe7142`)*
#### Task 10: Wire Interactive Board into Live Master Schedule (`Driver` & `Manager`) *(Done — `140da2b`)*
#### Task 11: Wire Drag-and-Drop into Draft Schedule Sandbox *(Done — `4456ffd`)*
#### Task 12: Sync Packaging Metadata, Add Frontend CI Job & Update Docs *(Done — `b122e87..48346fd`)*

## Wave 4: Initial Final Adversarial Review *(Done — Block on `47c77acbd2f3`)*
#### Task 13: Read-Only Adversarial Code Review & Full-Suite Stage 2 Gate *(Done — `.git/agy-review-47c77acbd2f3.md`)*

---

## Wave 5: Audit Remediation — Concurrency, Dialog Lifecycle & Frontend Polish (Sequential — 3 chats)

### Chat 5A: Optimistic Concurrency Token Binding (Draft Sandbox & Live Master Board)
**Model:** Gemini 4 Neon (High) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 5 / Tasks 14–15 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run Stage 1 and commit each concern. At handoff, run Stage 2 (`--full-suite`) and `_evidence.py check` if this chat closes the milestone or delivers a high-risk/high-importance change, planned or discovered. Use `--reuse-stage2` only for inputs covered by the evidence. Record results in @docs/HANDOFF.md and commit.
```

#### Task 14: Bind Draft Sandbox Snapshot `saved_at` Token Across Persistence, Auth & Tab Wiring
- **Model:** Gemini 4 Neon (High) — cross-layer optimistic concurrency token hydration (`id=2`), manager-only isolation, and logout purge seam
- **Files:** [src/state_persistence.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/state_persistence.py) *(edit — emit manager-only `__draft_schedule_saved_at__`)*, [src/schedule_manager.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/schedule_manager.py) *(edit — hydrate and clear `_draft_schedule_saved_at`)*, [src/auth.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/auth.py) *(edit — purge `_draft_schedule_saved_at` on logout)*, [src/ui/draft_sandbox_tab.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/draft_sandbox_tab.py) *(edit — bind snapshot draft token and prefer `event.version_token`)*, [tests/test_state_persistence.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_state_persistence.py) *(edit — test manager-only draft timestamp hydration)*, [tests/test_auth.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_auth.py) *(edit — test logout purge of `_draft_schedule_saved_at`)*, [tests/test_draft_and_master_ui.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_draft_and_master_ui.py) *(edit — add real-DB concurrent draft conflict test)*
- **Closes:** Blocking #1, High #4
- **Serves:** A3, A5, A7
- **Outcome & Guardrails:** Prep-formats legacy files first (`AGENTS.md` §5.2), returns manager-only `__draft_schedule_saved_at__` during DB hydration, purges it on logout, binds it in Draft Sandbox, and prefers `event.version_token` fail-closed so concurrent draft edits raise `BoardConflictError`; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_draft_and_master_ui.py tests/test_state_persistence.py tests/test_auth.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/state_persistence.py src/schedule_manager.py src/auth.py src/ui/draft_sandbox_tab.py tests/test_state_persistence.py tests/test_auth.py tests/test_draft_and_master_ui.py` (Stage 2 runs at Task 15 handoff).

#### Task 15: Bind Live Master Board Snapshot Token & Auto-Sync on Stale Edit Toggle
- **Model:** Gemini 4 Neon (High) — live optimistic concurrency token binding and stale-session DB resync (escalated from `Neon (Medium)` audit finding)
- **Files:** [src/ui/master_board.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/master_board.py) *(edit — bind `_published_schedule_sync_token` and auto-sync stale toggle-ON)*, [tests/test_interactive_master_board.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_interactive_master_board.py) *(edit — add real-DB live conflict and stale-toggle auto-sync tests)*
- **Closes:** Blocking #2, High #4
- **Serves:** A4, A5, A7
- **Outcome & Guardrails:** Binds hydrated `_published_schedule_sync_token` for live `manager_edit` payloads instead of stamping stale `block_res` with a fresh DB token; toggling Edit Live Schedule ON when DB advanced auto-syncs session state with a notice first, while later concurrent edits raise `BoardConflictError`; follows `docs/INVARIANTS.md`.
- **Verification:** Stage 2 (persisted draft/live optimistic concurrency & auth session-purge seams) — Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_interactive_master_board.py`; Green Stage 2: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check app.py src/auth.py src/board_actions.py src/schedule_manager.py src/state_persistence.py src/ui/board_dialogs.py src/ui/draft_sandbox_tab.py src/ui/interactive_board/__init__.py src/ui/master_board.py tests/test_auth.py tests/test_board_actions.py tests/test_board_dialogs.py tests/test_draft_and_master_ui.py tests/test_interactive_board_component.py tests/test_interactive_master_board.py tests/test_state_persistence.py` and `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`.
- **Handoff:** Both Draft Sandbox and Live Master Board bind hydrated snapshot tokens end-to-end with real-DB concurrent conflict tests green under Python Stage 2 and `_evidence.py check`.

---

### Chat 5B: Conflict Recovery Buttons, Namespaced Notices, Email Status & Dialog Lifecycle
**Model:** Gemini 4 Neon (High) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 5 / Tasks 16–19 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run Stage 1 and commit each concern. At handoff, run Stage 2 (`--full-suite`) and `_evidence.py check` if this chat closes the milestone or delivers a high-risk/high-importance change, planned or discovered. Use `--reuse-stage2` only for inputs covered by the evidence. Record results in @docs/HANDOFF.md and commit.
```

#### Task 16: Session-Backed Conflict Banners & Reachable Reload Buttons Across All Three Flows
- **Model:** Gemini 4 Neon (High) — Streamlit rerun lifecycle and `event_id` deduplication seam across pickup, live-edit, and draft conflict recovery
- **Files:** [src/ui/board_dialogs.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/board_dialogs.py) *(edit — persist pickup/live conflict state and top-level Reload buttons)*, [src/ui/draft_sandbox_tab.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/draft_sandbox_tab.py) *(edit — persist draft conflict banner and top-level Reload button)*, [tests/test_board_dialogs.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_board_dialogs.py) *(edit — split pickup/live conflict recovery into two-pass rerun tests)*, [tests/test_draft_and_master_ui.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_draft_and_master_ui.py) *(edit — add two-pass draft conflict reload test via tab seam)*
- **Closes:** High #1, High #4
- **Serves:** A2, A3, A4, A5
- **Outcome & Guardrails:** Persists `BoardConflictError` and `SwapConflictError` banners in namespaced `st.session_state` keys and renders all three `Reload Latest` buttons at top level so clicking Reload on a second rerun syncs PostgreSQL and clears the conflict banner; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_board_dialogs.py tests/test_draft_and_master_ui.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/ui/board_dialogs.py src/ui/draft_sandbox_tab.py tests/test_board_dialogs.py tests/test_draft_and_master_ui.py`.

#### Task 17: Namespace `BOARD_FLASH_NOTICE_KEY` Per Board Section
- **Model:** Gemini 4 Neon (Medium) — cross-tab Streamlit session notice isolation between Draft Sandbox and Live Master Board
- **Files:** [src/ui/board_dialogs.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/board_dialogs.py) *(edit — scope flash notice writes by target `key_prefix`)*, [src/ui/master_board.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/master_board.py) *(edit — pop only notices matching `key_prefix` and forward target)*, [src/ui/draft_sandbox_tab.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/draft_sandbox_tab.py) *(edit — write draft save notice to `draft_sandbox` flash key)*, [tests/test_interactive_master_board.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_interactive_master_board.py) *(edit — test Draft Sandbox never steals Live Master Board notices)*
- **Closes:** High #2
- **Serves:** A2, A3, A4
- **Outcome & Guardrails:** Scopes `BOARD_FLASH_NOTICE_KEY` by board `key_prefix` so rendering `tab_draft` before `tab_master` never steals or swallows Live Master Board or Driver pickup confirmation banners; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_interactive_master_board.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/ui/board_dialogs.py src/ui/master_board.py src/ui/draft_sandbox_tab.py tests/test_interactive_master_board.py tests/test_board_dialogs.py tests/test_draft_and_master_ui.py`.

#### Task 18: Parse Real `_send_hub_email_notification` Delivery Status in Live-Edit Review
- **Model:** Gemini 4 Neon (Medium) — canonical email-service return-schema contract and test double alignment
- **Files:** [src/ui/board_dialogs.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/board_dialogs.py) *(edit — read `log_entry.delivery_status`, `mode`, and `error`)*, [tests/test_board_dialogs.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_board_dialogs.py) *(edit — match real email return schema for sent, prepared, and error)*
- **Closes:** Medium #1, High #4
- **Serves:** A4
- **Outcome & Guardrails:** Extracts delivery status from `(email_res.get("log_entry") or {}).get("delivery_status") or email_res.get("mode", "prepared")` and surfaces `email_res.get("error")` on failure, updating test doubles to match `_send_hub_email_notification`'s real return dict; follows `docs/INVARIANTS.md`.
- **Verification:** Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_board_dialogs.py`; Green Stage 1: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/ui/board_dialogs.py tests/test_board_dialogs.py`.

#### Task 19: Prevent Stuck `PENDING_*` Dialog Reopen Loops & Stacked-Block Double-Dialog Crashes
- **Model:** Gemini 4 Neon (High) — `@st.dialog` dismissal lifecycle and multi-block single-dialog guard (escalated from `Neon (Medium)` audit finding)
- **Files:** [src/ui/master_board.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/master_board.py) *(edit — handle fresh block events first with single-dialog guard)*, [src/ui/board_dialogs.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/board_dialogs.py) *(edit — retain `PENDING_PICKUP_EVENT_KEY` only during unverified PIN gate)*, [tests/test_interactive_master_board.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_interactive_master_board.py) *(edit — test `×`/Escape dismissal and stacked-block single-dialog switch)*
- **Closes:** High #3
- **Serves:** A2, A4
- **Outcome & Guardrails:** Collects fresh component events across all blocks before resuming pending modals, enforces one `@st.dialog` per rerun, and clears `PENDING_*` state on open except during an unverified Driver PIN gate so `×`/Escape dismissal never reopens or crashes; follows `docs/INVARIANTS.md`.
- **Verification:** Stage 2 (multi-role dialog lifecycle, conflict recovery & cross-tab notice isolation) — Red: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_interactive_master_board.py`; Green Stage 2: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check app.py src/auth.py src/board_actions.py src/schedule_manager.py src/state_persistence.py src/ui/board_dialogs.py src/ui/draft_sandbox_tab.py src/ui/interactive_board/__init__.py src/ui/master_board.py tests/test_auth.py tests/test_board_actions.py tests/test_board_dialogs.py tests/test_draft_and_master_ui.py tests/test_interactive_board_component.py tests/test_interactive_master_board.py tests/test_state_persistence.py` and `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`.
- **Handoff:** All three conflict reload buttons, scoped flash notices, email delivery status parsing, and `@st.dialog` single-dialog/dismissal lifecycle pass Python Stage 2 and `_evidence.py check`.

---

### Chat 5C: Frontend Roster Shift-Count Delta, Explicit Save Label & Bundle Rebuild
**Model:** Gemini 4 Hydrogen (High) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 5 / Tasks 20–21 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run Stage 1 and commit each concern. At handoff, run Stage 2 (`--full-suite`) and `_evidence.py check` if this chat closes the milestone or delivers a high-risk/high-importance change, planned or discovered. Use `--reuse-stage2` only for inputs covered by the evidence. Record results in @docs/HANDOFF.md and commit.
```

#### Task 20: Fix Week-Filtered Roster Shift Counts Using Base-to-Staged Row Delta
- **Model:** Gemini 4 Hydrogen (High) — spec-driven TypeScript shift-count delta logic and Vitest tests
- **Files:** [src/ui/interactive_board/frontend/src/guardrails.ts](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/guardrails.ts) *(edit — add base-to-staged delta shift counter over `driver.scheduledShifts`)*, [src/ui/interactive_board/frontend/src/App.tsx](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/App.tsx) *(edit — pass full-cycle baseline plus staged delta to `DriverRosterRail`)*, [src/ui/interactive_board/frontend/src/guardrails.test.ts](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/guardrails.test.ts) *(edit — test Week 1/Week 2 filtered shift counts under staged edits)*, [src/ui/interactive_board/frontend/src/BoardGrid.test.tsx](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/BoardGrid.test.tsx) *(edit — verify roster chip shows full 14-day ratio under week filter)*
- **Closes:** Medium #2
- **Serves:** A3, A4, A6
- **Outcome & Guardrails:** Computes Driver Roster shift totals as `(driver.scheduledShifts ?? 0)` plus the staged delta from `payload.rows` so Week 1 and Week 2 filtering displays accurate 14-day counts alongside `target2wk`; follows `docs/INVARIANTS.md`.
- **Verification:** From `src/ui/interactive_board/frontend/`: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-ts-build/scripts/run_ts_checks.py" src/guardrails.ts src/App.tsx src/guardrails.test.ts src/BoardGrid.test.tsx` and `npm run format:check`.

#### Task 21: Replace `isPrimary` Save-Button Proxy With Explicit `editTarget` Contract & Rebuild Bundle
- **Model:** Gemini 4 Hydrogen (High) — cross-stack `editTarget` (`"live"` | `"draft"`) field addition and Vite production bundle rebuild
- **Files:** [src/board_actions.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/board_actions.py) *(edit — add optional `edit_target` to payload builders)*, [src/ui/master_board.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/master_board.py) *(edit — pass explicit `edit_target` for draft vs live edit modes)*, [src/ui/interactive_board/frontend/src/types.ts](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/types.ts) *(edit — add optional `editTarget` to `BoardPayload` and runtime guard)*, [src/ui/interactive_board/frontend/src/App.tsx](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/App.tsx) *(edit — derive Save/Review button label from `editTarget`)*, [tests/test_board_actions.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_board_actions.py) *(edit — verify `editTarget` serialization for draft and live payloads)*, [src/ui/interactive_board/frontend/src/BoardGrid.test.tsx](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/interactive_board/frontend/src/BoardGrid.test.tsx) *(edit — verify draft vs live save button labels across primary/stacked)*
- **Closes:** Nit #1
- **Serves:** A3, A4, A8
- **Outcome & Guardrails:** Replaces the `isPrimary` save-button proxy with an explicit `editTarget` (`live` vs `draft`) field across `src/board_actions.py`, `src/ui/master_board.py`, and the React frontend, rebuilding committed `frontend/build/` assets (`D-011`); follows `docs/INVARIANTS.md`.
- **Verification:** Stage 2 (cross-stack payload contract & committed Vite bundle parity; run both stacks) — Python from repo root: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check app.py src/auth.py src/board_actions.py src/schedule_manager.py src/state_persistence.py src/ui/board_dialogs.py src/ui/draft_sandbox_tab.py src/ui/interactive_board/__init__.py src/ui/master_board.py tests/test_auth.py tests/test_board_actions.py tests/test_board_dialogs.py tests/test_draft_and_master_ui.py tests/test_interactive_board_component.py tests/test_interactive_master_board.py tests/test_state_persistence.py`; TS from `src/ui/interactive_board/frontend/`: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-ts-build/scripts/run_ts_checks.py" --full-suite --security --build --audit src/App.tsx src/BoardGrid.test.tsx src/BoardGrid.tsx src/DriverRosterRail.tsx src/guardrails.test.ts src/guardrails.ts src/main.test.tsx src/main.tsx src/types.ts src/vite.config.test.ts vite.config.ts` and `npm run format:check`; from repo root: `git diff --exit-code src/ui/interactive_board/frontend/build/` and `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`.
- **Handoff:** All 9 Wave 4 audit findings (2 Blocking, 4 High, 2 Medium, 1 Nit) are remediated, `frontend/build/` is rebuilt in parity, and dual-stack Stage 2 + `_evidence.py check` pass.

---

## Wave 6: Adversarial Delta Re-Check & Final Sign-Off Gate (Sequential — 1 chat)

### Chat 6A: Read-Only Adversarial Delta Re-Check
**Model:** Gemini 4 Neon (High) *(Fresh chat)*
```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Run read-only adversarial-code-review on commits 47c77acbd2f3..<head-sha> using only @docs/ROADMAP.md and @docs/INVARIANTS.md, taking the first-pass diff from `blind_diff.py 47c77acbd2f3` and verifying all Blocking/High/Medium/Nit items from `.git/agy-review-47c77acbd2f3.md`; run Stage 2 yourself without `--reuse-stage2`, confirm `_evidence.py check`, and end with Ship/Block.
```

#### Task 22: [isolated] Read-Only Adversarial Delta Re-Check & Full-Suite Stage 2 Gate
- **Model:** Gemini 4 Neon (High) — mandatory read-only final review floor and cross-stack Stage 2 verification gate
- **Files:** None *(read-only adversarial delta review of `47c77acbd2f3..HEAD`)*
- **Serves:** A1, A2, A3, A4, A5, A6, A7, A8
- **Outcome & Guardrails:** Audits all Wave 5 remediation commits (`47c77ac..HEAD`) against `.git/agy-review-47c77acbd2f3.md`, runs fresh Python and TypeScript Stage 2 checks without `--reuse-stage2`, confirms `_evidence.py check`, and issues advisory `Ship` or `Block` pending owner `A1`–`A8` sign-off; follows `docs/INVARIANTS.md`.
- **Verification:** Full Stage 2 (delta review gate, no `--reuse-stage2`) — Python from repo root: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check app.py src/auth.py src/board_actions.py src/schedule_manager.py src/state_persistence.py src/ui/board_dialogs.py src/ui/draft_sandbox_tab.py src/ui/interactive_board/__init__.py src/ui/master_board.py tests/test_auth.py tests/test_board_actions.py tests/test_board_dialogs.py tests/test_draft_and_master_ui.py tests/test_interactive_board_component.py tests/test_interactive_master_board.py tests/test_state_persistence.py`; TS from `src/ui/interactive_board/frontend/`: `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-ts-build/scripts/run_ts_checks.py" --full-suite --security --build --audit src/App.tsx src/BoardGrid.test.tsx src/BoardGrid.tsx src/DriverRosterRail.tsx src/guardrails.test.ts src/guardrails.ts src/main.test.tsx src/main.tsx src/types.ts src/vite.config.test.ts vite.config.ts` and `npm run format:check`; from repo root: `git diff --exit-code src/ui/interactive_board/frontend/build/` and `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check` + owner walkthrough of `A1`–`A8` logged in `docs/HANDOFF.md`.

---

## Wave Execution & Fresh-Chat Map

| Wave / Chat | Tasks | Mode | Model | Handoff Boundary |
|---|---|---|---|---|
| Wave 1 *(Done)* | Tasks 1–4 | sequential chat | Gemini 4 Neon (Medium) | Done (`36e3c3f..429ff9a`) |
| Wave 2 *(Done)* | Tasks 5–8 | sequential chat | Gemini 4 Hydrogen (High) | Done (`33fd44c..6031030`) |
| Wave 3 *(Done)* | Tasks 9–12 | sequential chat | Gemini 4 Neon (Medium) | Done (`abe7142..48346fd`) |
| Wave 4 *(Done)* | Task 13 | isolated chat | Gemini 4 Neon (High) | Done (`47c77ac` — Block) |
| Wave 5 / Chat 5A | Tasks 14–15 | batched chat | Gemini 4 Neon (High) | Stage 2 (draft/live optimistic concurrency & auth logout purge) |
| Wave 5 / Chat 5B | Tasks 16–19 | batched chat | Gemini 4 Neon (High) | Stage 2 (conflict reload buttons, notice scoping, email status & dialog lifecycle) |
| Wave 5 / Chat 5C | Tasks 20–21 | batched chat | Gemini 4 Hydrogen (High) | Stage 2 (cross-stack `editTarget`, roster delta counts & Vite bundle parity; both stacks green) |
| Wave 6 / Chat 6A | Task 22 | isolated chat | Gemini 4 Neon (High) | Stage 2 (read-only delta re-check, no `--reuse-stage2`; both stacks green) |
