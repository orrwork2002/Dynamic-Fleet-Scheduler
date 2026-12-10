# `src/` — Domain, Solver, Persistence & Service Layer Rules

## Local Invariants & Contracts
- **Domain & CP-SAT solver (`models.py`, `solver.py`, `mid_cycle_freeze.py`, `guardrails.py`):**
  - Keep CP-SAT hard constraints intact: at most one driver per seat, at most one shift per driver per day, shift-window dedication (`Morning`/`Afternoon`), max 6 consecutive working days (`MAX_CONSECUTIVE_DAYS_LIMIT`), 2-person qualification for `crew_size=2` seats, and mid-cycle freeze clamping (`freeze_before_day_idx`).
  - Keep driver name aliases (`normalize_driver_name`) and open-shift tokens (`OPEN_SHIFTS_KEY`, `OPEN_SHIFT_LABEL`) centralized in `src/models.py`.
- **Async PostgreSQL persistence (`database.py`, `history_store.py`, `state_persistence.py`):**
  - Execute all async DB coroutines from synchronous callers via `run_async()` on the persistent background event loop (`get_background_event_loop()`); never call `asyncio.run()` against the module-level `AsyncEngine`.
  - Never read or mutate `st.session_state` inside `async def` DB coroutines (`run_async()`) or `asyncio.to_thread()` workers (Streamlit `ScriptRunContext` is thread-local and empty off the main thread); pass explicit snapshots/arguments in and return updated state to the caller.
  - Never delete `AssignmentRecordORM` or overwrite `ActiveScheduleMetadataORM(id=1)` when `FleetScheduleSolver.solve()` returns a non-solution status (`INFEASIBLE`, `TIMEOUT`, `MODEL_INVALID`).
  - Acquire `SELECT ... FOR UPDATE` row locks in one canonical order across transactions: `SystemConstraintParamsORM(1)` first, then `ActiveScheduleMetadataORM` strictly in ascending `id` order (`1 → 2 → 3 → 4 → 5`).
  - Preserve Neon Serverless PgBouncer compatibility (`NullPool` default via `NEON_USE_NULL_POOL`, `statement_cache_size=0`, `command_timeout=30`) and `selectinload` eager loading on relationships.
  - Respect reserved `ActiveScheduleMetadataORM` singleton row IDs (`PRIMARY_ACTIVE_META_ID=1`, `DRAFT_SANDBOX_META_ID=2`, `STACKED_BLOCKS_META_ID=3`, `ARCHIVE_SNAPSHOT_META_ID=4`, `EMAIL_SETTINGS_META_ID=5`); store security state (shared app passcode hash/`passcode_version` and driver PIN hashes) in dedicated normalized tables (`app_security_settings`, `driver_pins`) and append delivery logs to `email_dispatch_logs` per `D-005` instead of overloading `ActiveScheduleMetadataORM` IDs.
  - Read `.agents/skills/safe-db-migration/SKILL.md` before changing any ORM table, column, constraint, or index.
- **Auth & role enforcement (`auth.py`, `swap_routes.py`, `attendance_service.py`):**
  - Enforce server-side role guards (`require_passcode`, `require_driver_pin`, `require_manager`) on every protected mutation, privileged read/hydration (`_load_extended_state_from_db`, `load_schedule_history`, `load_persistent_app_state`), and manager-only export (`.xlsx`). Re-validate `passcode_version` and `pin_version` against PostgreSQL whenever a caller omits explicit version arguments (fail closed, never skip). Never store or log plaintext PINs, passcodes, or API keys.

## Forbidden Patterns
- Do not add new `import streamlit` dependencies in `src/` modules (10 legacy modules currently import `streamlit`: `attendance_service.py`, `auth.py`, `database.py`, `email_service.py`, `gemini_swap_assistant.py`, `guardrails.py`, `models.py`, `schedule_manager.py`, `solver.py`, `state_persistence.py`) or import from `src/ui/` or `app.py`.
- Do not swallow database, solver, or Gemini API exceptions with bare `except:` or `except Exception: pass`.
- Do not hardcode real credentials, production `DATABASE_URL`s, or unbounded worker counts.

## Layer Verification
- `python -m py_compile src/<modified>.py`
- `ruff check src/<modified>.py`
- `mypy src/<modified>.py`
- `pytest tests/test_solver.py tests/test_guardrails.py tests/test_persistence.py tests/test_swap_routes.py tests/test_auth.py tests/test_gemini_swap_assistant.py`
