# Project Invariants — Interactive Schedule Board Milestone

## Security, Auth & Privacy
- **Server-Side RBAC & Revocation:** Every board payload build, tap-pickup submit, and draft/live batch edit enforces `require_passcode`, `require_driver_pin`, or `require_manager` in `src/` with DB `passcode_version`/`pin_version` re-checks (fail closed); UI visibility never substitutes for server checks.
- **D-003 Driver Privacy:** Never include unmasked call-out driver names, inactive/removed roster profiles, manager notes, or edit-mode flags in any browser JSON payload when `is_manager=False` (a PIN-verified driver sees only their own call-out attribution).
- **Secrets & Input Hygiene:** Never leak `DATABASE_URL`, `MANAGER_PIN`, SMTP passwords, API keys, or raw PIN/passcode hashes into component props, browser state, logs, or UI errors; keep all PIN/passcode inputs inside `st.form(..., clear_on_submit=True)`.
- **Past Schedules Read-Only:** `_render_master_schedule_section` defaults to `board_mode="read_only"`; `src/ui/past_schedules_tab.py` never renders tap-pickup or drag-edit controls.

## Data Integrity, Locking & Layer Boundaries
- **Canonical Lock Order (`D-008`):** Acquire `SELECT ... FOR UPDATE` strictly as `SystemConstraintParamsORM(1)` → `ActiveScheduleMetadataORM` ascending (`1 → 2 → 3 → 4 → 5`); live primary commits keep `AssignmentRecordORM` and `ActiveScheduleMetadataORM(id=1)` strictly synchronized.
- **Optimistic Concurrency:** Both draft (`id=2`) and live (`id=1`/`id=3`) batch commits verify `expected_saved_at` / `expected_version_token` inside the row-locked transaction and raise `BoardConflictError` on mismatch with zero partial writes.
- **Call-Out Cell & Tap Boundaries (`D-009` / `D-010`):** Drivers may tap only `OPEN` slots (never masked `CALLED OUT` cells); Managers may drop a replacement driver onto a non-draggable `CALLED OUT` cell to backfill it (vacating any source shift to `OPEN` and preserving `CallOutRecordORM` and the original driver's `CALLED OUT` lookup entry).
- **Zero New `streamlit` Imports in `src/`:** `src/board_actions.py` is pure Python with zero `streamlit` imports and never reads or mutates `st.session_state` inside `run_async()` / `_bg_loop` coroutines.
- **Reuse Canonical Helpers:** Delegate open-shift submission to `src/swap_routes.py`, diffs to `src/schedule_diff.py`, streaks to `src/guardrails.py`, emails to `src/email_service.py`, and PIN gates to `src/ui/individual_schedule.py`.

## Frontend, Resilience & Verification
- **Degraded-DB & Event Idempotency:** Disable all board pickup/edit actions when `db_read_error` is true, deduplicate component return payloads by monotonic `event_id` across reruns, namespace all Streamlit widget keys, and fall back to static HTML if built assets are absent.
- **Frontend Asset & Runner Hygiene (`D-011`):** Keep React/TS code under `src/ui/interactive_board/frontend/`, emit compiled static assets to `src/ui/interactive_board/frontend/build/` (auto-skipped by `_receipt.py`/`run_ts_checks.py`, tracked in git via anchored `/build/`), ignore `node_modules/`, run `run_ts_checks.py` from `frontend/` with relative targets, and cover every `.ts`/`.tsx` production file with runtime-importing tests (`import type` does not count).
- **Real-Seam Role Testing & Dual-Stack Gates:** Cover allowed + denied paths per role (Unauthenticated, Driver, Manager) plus conflict, stale-version, and degraded-DB edge cases; mock only external APIs (SMTP/Gemini), never local `src/` services; run both `run_checks.py` and `run_ts_checks.py` on the final state before `_evidence.py check` whenever both stacks have branch changes.
