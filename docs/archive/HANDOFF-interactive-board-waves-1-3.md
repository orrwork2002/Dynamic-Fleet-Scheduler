# Interactive Schedule Board — Milestone Handoff Log

- **Milestone:** Option 2 — Interactive Schedule Board (Driver Tap-to-Pick-Up + Manager Draft & Live Drag-and-Drop)
- **Target Branch:** `feat/interactive-schedule-board` (to be cut from `main` in Chat 1A after the planning docs commit)
- **Accepted Decisions (`2026-12-10`):** `D-009` (Driver tap-pickup strictly on `★ OPEN SHIFT`/`★ OPEN SEAT` → `Pending` Swap Portal request), `D-010` (Manager `"✏️ Edit Live Schedule"` toggle + staged Undo/diff/email modal + direct drop backfill onto non-draggable `CALLED OUT` cells preserving `CallOutRecordORM`), `D-011` (committed Vite bundle in `frontend/build/` + CI parity), `D-012` (mobile tap-source → tap-target fallback) — see `docs/DECISIONS.md`.
- **Status:** Decisions `D-009`–`D-012` confirmed by owner; planning docs committed on `main` and ready for Chat 1A launch.

---
*(Append ~100–150 word delta per completed chat below, including changed files, per-commit `+ins/-del` stats, commit SHA, checks run, and any open follow-ups.)*

### Chat 1A — Branch Setup, `.gitignore` Anchoring & Baseline Check
- **Branch:** Cut `feat/interactive-schedule-board` from `main` (`26fdde0`).
- **Changed files & commits:**
  - `36e3c3f` — `.gitignore` (`+4/-1`): anchored `/build/` so `src/ui/interactive_board/frontend/build/` remains trackable (`D-011`) while root Python `build/` stays ignored, and added `node_modules/`.
- **Checks run:**
  - `git check-ignore -v` confirmed `build/foo` and `src/ui/interactive_board/frontend/node_modules/pkg` are ignored while `src/ui/interactive_board/frontend/build/index.html` is unignored.
  - `validate_roadmap.py docs/ROADMAP.md` — `[PASS]` (7 chat boundaries, 13 tasks).
  - `run_checks.py --full-suite --security` — `[PASS]` (63 files byte-compiled, 34 import smoke checks, Ruff lint/import/security, Mypy, Pytest 472 passed / 14 skipped).
- **Open follow-ups:** Ready for Wave 1 / Chat 1B (`Tasks 2–4` in `src/board_actions.py` and `tests/test_board_actions.py`).


### Chat 1B — Server-Side Board Payload, Batch Edits & Tap-Pickup Services (Wave 1 / Tasks 2–4)
- **Branch:** `feat/interactive-schedule-board`
- **Changed files & commits:**
  - `d2805b5` — `src/board_actions.py`, `tests/test_board_actions.py` (`+894/-0`): added pure-Python role-safe board payload builder (`build_board_payload`, `build_board_payload_verified`) enforcing `require_passcode`, `require_manager` for edit mode, `D-003` call-out redaction & active-roster filtering, `D-009`/`D-010` cell interactivity flags, and `db_read_error` lockouts.
  - `50b3f8c` — `src/board_actions.py`, `tests/test_board_actions.py` (`+1347/-4`): added batch edit validator (`apply_board_edits`), version probes (`get_draft_schedule_version`, `get_live_schedule_version_token`), and atomic draft (`id=2`) + live (`id=1` + `AssignmentRecordORM` / `id=3` stacked blocks) commits in `D-008` lock order with `BoardConflictError` concurrency checks and `D-010` call-out backfill preservation.
  - `9ea6c68` — `src/board_actions.py`, `tests/test_board_actions.py` (`+382/-0`): added Driver tap-to-pick-up preview (`preview_open_shift_pickup`) and `Pending` submission (`submit_open_shift_pickup_db`) delegating to `src/swap_routes.py` with PIN/passcode RBAC and `SwapConflictError` handling.
- **Checks run:**
  - Red proofs recorded for Tasks 2, 3, and 4 via `run_checks.py --expect-red tests/test_board_actions.py`.
  - Stage 2 `run_checks.py --full-suite --security --format-check src/board_actions.py tests/test_board_actions.py` — `[PASS]` (byte-compile, import smoke, Ruff lint/format/security, Mypy, Pytest 487 passed / 14 skipped; 15 new board action tests).
  - `_evidence.py check` & `_receipt.py check --scoped` — `[PASS]`.
- **Open follow-ups:** Ready for Wave 2 / Chat 2A (`Task 5` — Vite + React + TypeScript + Biome frontend scaffold).


### Wave 1 Adversarial Review Remediation (`feat/interactive-schedule-board`, `6f01af6..429ff9a`)
- **Model used:** `Gemini 4 Neon (High)`
- **Changed files & commits:**
  - `2936fb6` — `src/board_actions.py`, `tests/test_board_actions.py` (`+411/-176`): remediated High #4–#6 + Medium #8–#9 / Nit #11 (fail-closed `None` concurrency tokens on draft/live commits, canonical `.to_domain()` hydration preserving all 16 `SolverConfig` weights and `available_weekdays=[]`, `PAYLOAD_JSON_KEY` unwrapping + `FOR UPDATE` `AssignmentRecordORM` reconciliation, active DB roster merge on draft/stacked commits with `cycle_dates.week1_start` lookup fallback, sibling-seat half-day grounded check, `assign` delimiter/active-roster validation, and `kind="swap"` + hydration tests).
  - `429ff9a` — `src/board_actions.py`, `tests/test_board_actions.py` (`+395/-40`): remediated Blocking #1–#2, High #3, High #7, and Medium #10 (`require_driver_pin(..., allow_manager=True)` with optional `current_pin_version` in `preview_open_shift_pickup`, fail-closed DB `passcode_version`/`pin_version` re-checks at transaction start before slot validation in `submit_open_shift_pickup_db`, live primary `id=1` / stacked `id=3` TOCTOU re-validation, duplicate `Pending` pickup rejection, and replace-or-append streak simulation).
- **Checks run:**
  - Red proofs recorded for both commits via `run_checks.py --expect-red tests/test_board_actions.py` (`5 failed` for Commit 1; `3 failed` for Commit 2).
  - Fresh Stage 2 `run_checks.py --full-suite --security --format-check src/board_actions.py tests/test_board_actions.py` — `[PASS]` (byte-compile, import smoke, Ruff lint/format/security, Mypy, Pytest 493 passed / 14 skipped; 21 tests in `tests/test_board_actions.py`, 0 skipped).
  - `_evidence.py check` — `[PASS]` (`HEAD 429ff9a4b888`).
- **Open follow-ups:** Ready for Wave 1 adversarial delta re-check before starting Wave 2 / Chat 2A.


### Chat 2A — Frontend Toolchain & Package Scaffold (Wave 2 / Task 5)
- **Branch:** `feat/interactive-schedule-board`
- **Changed files & commits:**
  - `33fd44c` — `src/ui/interactive_board/frontend/{package.json,package-lock.json,tsconfig.json,vite.config.ts,biome.json,index.html,src/main.tsx,src/main.test.tsx,build/}` (`+3716/-0`): scaffolded Vite 6 + React 18 + strict TypeScript 5 + `@dnd-kit/core` + `streamlit-component-lib` + Biome 2.6 + Vitest 5 (jsdom) toolchain with committed `package-lock.json` and relative-path bundle output in `build/` (`D-011`).
- **Checks run:**
  - `run_ts_checks.py --security --build --audit --allow-untested vite.config.ts src/main.tsx src/main.test.tsx vite.config.ts` (from `frontend/`) — `[PASS]` (TypeScript typecheck, Biome lint, commercial security scan, Vite build, 170-package license audit, `npm audit` 0 vulnerabilities, Vitest 2 passed / 0 skipped; `[UNTESTED] vite.config.ts` opted out as Vite/Vitest build config). Note: `run_ts_checks.py --format-check` fails on Biome because Biome CLI rejects `--check` on `biome format`; `npm run format:check` (`biome format src vite.config.ts`) and `biome format .` both passed with exit 0.
  - `npm run typecheck` (`tsc --noEmit`) — `[PASS]`.
  - `_receipt.py check --scoped` — `[PASS]` (5 branch changes verified, clean working tree).
- **Open follow-ups:** Ready for Wave 2 / Chat 2B (`Tasks 6–8` — runtime types/guardrails/undo, React DnD board & roster rail, Python component wrapper, and dual-stack Stage 2).


### Chat 2B — Interactive Board Frontend & Python Component Wrapper (Wave 2 / Tasks 6–8)
- **Branch:** `feat/interactive-schedule-board`
- **Changed files & commits:**
  - `1dc2c4b` — `src/ui/interactive_board/frontend/src/{types.ts,guardrails.ts,guardrails.test.ts}` (`+1573/-0`): added runtime `isBoardPayload` / `BOARD_MODES` contract guards, green/amber/red drop-target guardrail evaluator (`D-010` `CALLED OUT` backfill targets, frozen/grounded/double-book blocks, 2-crew/PTO/availability/shift/>6d streak warnings), and Undo/Redo/Discard staging reducer.
  - `6c199b0` — `src/ui/interactive_board/frontend/{src/{styles.css,DriverRosterRail.tsx,BoardGrid.tsx,App.tsx,main.tsx,BoardGrid.test.tsx,main.test.tsx,vite.config.test.ts},build/}` (`+2198/-61`): built dark-slate responsive React/dnd-kit schedule grid, 2-crew seat targeting, active Driver Roster rail, Driver tap-to-pickup (`D-009`), Manager tap-to-edit mobile fallback (`D-012`), `dbReadError` lockouts, and updated Vite production bundle in `build/` (`D-011`). Added `vite.config.test.ts` so `vite.config.ts` is runtime-tested without `--allow-untested`.
  - `6031030` — `src/ui/interactive_board/__init__.py`, `tests/test_interactive_board_component.py` (`+717/-0`): added Streamlit `declare_component` wrapper with monotonic `event_id` rerun deduplication, mode/degraded-DB event gating, and automatic XSS-escaped static HTML fallback when `frontend/build/` is absent.
- **Checks run:**
  - TS Stage 2 `run_ts_checks.py --full-suite --security --build --audit ...` (from `frontend/`, all 11 TS targets including `vite.config.ts`) — `[PASS]` (TypeScript typecheck, Biome lint, commercial security scan, Vite build, 170-package license audit, `npm audit`, Vitest 14 passed / 0 skipped).
  - `npm run format:check` (`biome format src vite.config.ts`) — `[PASS]` (12 files).
  - Python Stage 2 `run_checks.py --full-suite --security --format-check src/board_actions.py src/ui/interactive_board/__init__.py tests/test_board_actions.py tests/test_interactive_board_component.py` — `[PASS]` (byte-compile, 2 import smoke checks, Ruff lint/format/security, Mypy, Pytest 500 passed / 14 skipped).
  - `_evidence.py check` & `_receipt.py check --scoped` — `[PASS]` (Python 4 targets + TypeScript 11 targets verified; 15 branch changes verified, clean working tree).
- **Open follow-ups:** Ready for Wave 3 / Chat 3A (`Tasks 9–11` — `@st.dialog` pickup/review modals, Live Master Board wiring, and Draft Sandbox drag-and-drop wiring).


### Chat 3A — Modal Flows, Live Master Board & Draft Sandbox Integration (Wave 3 / Tasks 9–11)
- **Branch:** `feat/interactive-schedule-board`
- **Changed files & commits:**
  - `abe7142` — `src/ui/board_dialogs.py`, `tests/test_board_dialogs.py` (`+1317/-0`): added `@st.dialog` open-shift pickup modal (active-roster selector + `_render_driver_pin_gate`, live availability/2-crew/streak badges, per-session rate limiting, `submit_open_shift_pickup_db`, and Dispatch Manager alerts per `D-009`) and Manager live-edit diff review modal (optional affected-driver email notification and `BoardConflictError` reload recovery per `D-010`).
  - `e802c8e` — `app.py`, `src/ui/master_board.py` (`+179/-61`): mechanical `ruff format` prep commit stripping UTF-8 BOM from `app.py` (`AGENTS.md` §5.2).
  - `140da2b` — `app.py`, `src/ui/master_board.py`, `tests/test_interactive_master_board.py` (`+677/-8`): defaulted `_render_master_schedule_section` to `read_only` (keeping Past Schedules strictly read-only), passed explicit `driver_pickup` and `manager_live_edit` modes from `app.py`, added `"✏️ Edit Live Schedule"` toggle across primary/stacked blocks, and enforced `db_read_error` lockouts.
  - `784749d` — `src/ui/draft_sandbox_tab.py`, `tests/test_draft_and_master_ui.py` (`+632/-181`): mechanical `ruff format` prep commit (`AGENTS.md` §5.2).
  - `4456ffd` — `src/ui/draft_sandbox_tab.py`, `tests/test_draft_and_master_ui.py` (`+739/-300`): wired `manager_draft_edit` drag-and-drop batch saves via `commit_draft_board_edits_db`, cleared cached `.xlsx` exports on save, surfaced stale-draft `BoardConflictError` with reload recovery, and moved the legacy manual form into an expander.
  - `eee5857` — `tests/test_interactive_master_board.py` (`+6/-1`): added runtime `import app` coverage check for `app.py`.
- **Checks run:**
  - Red proofs recorded for Task 9 (`tests/test_board_dialogs.py`) and Task 10 (`tests/test_interactive_master_board.py`) via `run_checks.py --expect-red`.
  - Python Stage 2 `run_checks.py --full-suite --security --format-check` (11 targets) — `[PASS]` (byte-compile, 6 import smoke checks, Ruff lint/format/security, Mypy, Pytest 521 passed / 14 skipped).
  - TypeScript Stage 2 `run_ts_checks.py --full-suite --security --build --audit` (11 targets from `frontend/`) — `[PASS]` (TypeScript typecheck, Biome lint, commercial security scan, Vite build, 170-package license audit, `npm audit`, Vitest 14 passed / 0 skipped).
  - `_evidence.py check` & `_receipt.py check --scoped` — `[PASS]` (Python 11 targets + TypeScript 11 targets verified; 22 branch changes verified, clean working tree).
- **Open follow-ups:** Ready for Wave 3 / Chat 3B (`Task 12` — sync `pyproject.toml`/`requirements.txt`, add Node 22 LTS frontend CI job in `.github/workflows/ci.yml`, and update `GEMINI.md` / `src/ui/GEMINI.md`).


### Chat 3B — Packaging Metadata, CI Parity & Docs Sync (Wave 3 / Task 12)
- **Branch:** `feat/interactive-schedule-board`
- **Changed files & commits:**
  - `b122e87` — `pyproject.toml`, `requirements.txt` (`+6/-3`): bumped `streamlit>=1.37.0` (for `@st.dialog`) in both manifests and configured `[tool.setuptools.package-data]` to ship `src.ui.interactive_board` `frontend/build/*` and `frontend/build/**/*` assets.
  - `e28ec56` — `.github/workflows/ci.yml` (`+41/-0`): added `verify-frontend` Node 22 LTS CI job running `npm ci`, Biome lint & format check, TypeScript typecheck, Vitest, Vite build, and `git diff --exit-code src/ui/interactive_board/frontend/build/` bundle parity.
  - `48346fd` — `GEMINI.md`, `src/ui/GEMINI.md` (`+10/-8`): documented `src/board_actions.py`, `src/ui/interactive_board/`, `src/ui/board_dialogs.py`, CI parity in `.github/workflows/ci.yml`, `node_modules/`/`build/` ignore rules, and frontend verification commands.
- **Checks run:**
  - Python Stage 2 `run_checks.py --full-suite --security --format-check` (11 targets) — `[PASS]` (byte-compile, 6 import smoke checks, Ruff lint/format/security, Mypy, Pytest 521 passed / 14 skipped).
  - TypeScript Stage 2 `run_ts_checks.py --full-suite --security --build --audit` (11 targets from `frontend/`) + `npm run format:check` (12 files) + `git diff --exit-code src/ui/interactive_board/frontend/build/` — `[PASS]` (TypeScript typecheck, Biome lint/format, commercial security scan, Vite build, 170-package license audit, `npm audit`, Vitest 14 passed / 0 skipped).
  - `_evidence.py check` — `[PASS]` (Python 11 targets + TypeScript 11 targets verified).
- **Open follow-ups:** Ready for Wave 4 / Chat 4A (`Task 13` — final read-only adversarial code review and full-suite Stage 2 gate on `26fdde0..HEAD`).
