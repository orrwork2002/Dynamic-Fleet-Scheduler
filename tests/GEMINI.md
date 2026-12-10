# `tests/` — Verification & Test Suite Rules

## Local Invariants & Contracts
- **Strict async mode:** `pyproject.toml` configures `asyncio_mode = "strict"` and `asyncio_default_fixture_loop_scope = "function"`. Mark every async test explicitly with `@pytest.mark.asyncio`.
- **Database fixture boundary (`conftest.py`):** `async_db_engine` and `async_db_session` use in-memory `sqlite+aiosqlite` with a `@compiles(JSONB, "sqlite")` shim. Use these for fast unit/service tests, but never treat SQLite passes as sufficient proof for PostgreSQL DDL, `JSONB` operators, `CheckConstraint` behavior, or Neon PgBouncer pooling—verify schema changes against a real dev/preview PostgreSQL database per `.agents/skills/safe-db-migration/SKILL.md`.
- **Streamlit & state isolation:** Use `fake_session_state` (`AttrDict`) and `monkeypatch` for `st.session_state`, `st.secrets`, and environment variables. Never mutate global `src.database.engine` or leave leaked `sys.modules`, `logging`, `st.secrets`, or env state across full-suite execution order.
- **Real seams & thread context:** Don't mock `src/` services between a caller and a contract it depends on (e.g., the solver under `state_persistence`); mock only external APIs (SMTP, Gemini). `st.session_state` is empty on `_bg_loop` and `asyncio.to_thread` threads: tests of code running there must fake session state per thread (or assert it isn't read), never with one dict visible from every thread.
- **Deterministic CP-SAT solver tests:** Give solver tests a small fixture that reaches `OPTIMAL` well inside a generous time limit and assert status and objective rather than wall-clock timeout output; where a solve limit matters, use `max_deterministic_time` with a fixed `random_seed`.
- **Auth, role & failure-path coverage:** Every passcode gate, privileged read/export, or role-restricted action in `src/auth.py`, `src/swap_routes.py`, `src/excel_exporter.py`, or manager services must have both an **allowed** test and a **denied** test per role (Unauthenticated, Driver, Dispatch Manager), plus failure-path tests for stale `passcode_version`/`pin_version` and `INFEASIBLE`/`TIMEOUT` solver returns.

## Forbidden Patterns
- Never point tests at a production PostgreSQL database, run destructive DDL (e.g., `alembic downgrade -1`) directly against `public` on `LOCAL_DEV_DATABASE_URL`, or make live network calls to Gemini (`google-genai`) or SMTP servers in unit tests. Isolate every opt-in Neon test inside an ephemeral `CREATE SCHEMA` / `DROP SCHEMA ... CASCADE` context verified via `SELECT current_schema()`.
- Never silence assertion or setup failures with broad `try/except` blocks inside tests.

## Layer Verification
- Scoped test run: `pytest tests/test_<target>.py -v`
- Full suite: `pytest`
