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
