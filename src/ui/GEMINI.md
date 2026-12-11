# `src/ui/` — Streamlit Presentation Layer Rules

## Local Invariants & Contracts
- **Role & passcode gate boundary:** Respect the entry passcode gate before rendering any schedule, roster, or swap portal content. Pass `is_manager` explicitly from `app.py` (`_is_manager_authenticated()`), and rely on backend role checks in `src/` rather than UI visibility alone for every manager-only action (Draft Sandbox publishing, CP-SAT solves, swap approvals, call-out/tardiness writes, and app passcode changes).
- **Role transitions & Driver privacy:** Re-hydrate or purge manager-only session state whenever the authenticated role changes (e.g., Driver → Manager sidebar unlock or Manager lock). Mask called-out driver names (`"CALLED OUT: <Name>"`) across **every** Driver-facing surface—including 2-crew co-driver labels, Individual Schedule, `.ics`/Google Calendar exports, and Swap Portal dropdowns—not only the Master Board.
- **Active revocation re-checks:** The per-rerun gate in `app.py` re-validates `passcode_version` and `pin_version` against PostgreSQL before any tab renders so passcode rotations and Manager PIN resets take effect on the next click (backed by `src/` service-level checks).
- **Recoverable degraded-DB mode:** Any per-click DB check that sets `db_read_error` must also clear it on a subsequent healthy check so transient Neon blips recover without restarting the session. Guard all tab-level render queries against `db_read_error` / DB exceptions with a sanitized warning banner, and disable all write/solve buttons (`disabled=db_degraded`) across every Manager tab.
- **Bounded UI caches & export privacy:** Every `@st.cache_data` decorator (especially binary `.xlsx` exports) must set `max_entries` (and/or `ttl`); keep full `.xlsx` downloads Manager-only (or redacted) so call-out attribution and driver notes never bypass Driver View masking.
- **Session state & persistence:** Initialize and refresh `st.session_state` through `src/schedule_manager.py` and `src/state_persistence.py`; run async service calls via `src.history_store.run_async` rather than creating ad-hoc event loops.
- **Widget key hygiene:** Always namespace Streamlit widget keys (e.g., `key_prefix="driver_master"` vs. `key_prefix="mgr_master"`) so shared views (`master_board.py`, `individual_schedule.py`, `swap_portal_tab.py`, `components.py`) never collide across reruns.
- **Presentation-only responsibility:** Keep CP-SAT formulation, compliance streak checks (`src/guardrails.py`), swap state transitions (`src/swap_routes.py`), board payload/commit orchestration (`src/board_actions.py`), and ORM persistence inside `src/`; UI tabs should validate inputs, invoke services, and render status/errors cleanly.
- **Custom interactive board component (`interactive_board/` & `board_dialogs.py`):** Declare the Streamlit component against `interactive_board/frontend/build/` (or `INTERACTIVE_BOARD_DEV_URL`), deduplicate returned events by monotonic `event_id` across reruns, fall back to static HTML when built assets are absent, keep `Past Schedules` strictly `read_only`, and disable all interactive pickup/edit controls while `db_read_error` is active. Keep React/TypeScript sources under `src/ui/interactive_board/frontend/` and commit updated `frontend/build/` assets whenever frontend code changes.

## Forbidden Patterns
- Never construct SQLAlchemy `AsyncSession` instances, run raw SQL/DDL, or import `src.database.engine` directly inside `src/ui/`.
- Never expose secrets (`DATABASE_URL`, `MANAGER_PIN`, `GEMINI_API_KEY`, SMTP passwords, or raw passcode hashes) in `st.write`, `st.error`, tooltips, or browser state.
- Never place password, PIN, or passcode inputs outside `st.form(..., clear_on_submit=True)` with persistent `st.session_state` widget keys, and purge any auth input keys in `logout_manager()`.
- Do not refactor oversized tabs (`swap_portal_tab.py`, `draft_sandbox_tab.py`) without first adding characterization tests covering the affected flows.

## Layer Verification
- **Python:** `python -m py_compile app.py src/ui/<modified>.py` and `ruff check app.py src/ui/<modified>.py`
- **Frontend (`src/ui/interactive_board/frontend/`):** `npm ci`, `npm run lint`, `npm run format:check`, `npm run typecheck`, `npm test`, `npm run build` (then `git diff --exit-code src/ui/interactive_board/frontend/build/` from repo root)
- **App smoke check:** `streamlit run app.py` (verify passcode-gated Driver view, Manager view, and interactive board fallback)
