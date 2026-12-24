# Driver performance scorecards · Milestone handoff

**Planned only.** No scorecard feature, migration, app check, review verdict, activation or owner acceptance has been completed by this document. Branch `feat/driver-performance-scorecards` uses base `62eecbbdfd94b42c8f013a79476d1bfe5081b996`. Previous [roadmap](archive/ROADMAP-driver-rankings-9f24a9c.md) and [handoff](archive/HANDOFF-driver-rankings-9f24a9c.md) retain prior results only.

**Next authorized implementation step** is [Wave 1 / Chat 1A](ROADMAP.md#chat-1a-legacy-observations-and-fixed-examples) after planning approval, a clean tree and the scoped receipt check. The supplied fixture is in the planning kit under `tests/fixtures/scorecards/`. Stage it only in Task 2. Task 28 installs the reference export prompt. If the kit moved, use the same relative paths in the extracted copy. Validate checksums before use.

**Carry forward.** D-014a–i plus the owner’s three-tier preview rules govern. No unresolved product interview. Record any implementation-only refinement with its test. Real isolated PostgreSQL, exact-build desktop/mobile and print, both verification stacks and an independent read-only review remain required. Do not deploy, use actual drivers, enable the default or merge.

## Execution log

Append only observed results per chat or joined wave. Give base/tip, actual routing, affected paths, per-commit stats, contract changes, evidence and unverified items, then next task. Keep final review independent and record sign-off only if given.

### Setup & Wave 1 / Chat 1A — Milestones Docs, Legacy Characterization & 104-Shift Fixture (Tasks 1–2)
- **Branch / Range:** `feat/driver-performance-scorecards` from base `62eecbbdfd94b42c8f013a79476d1bfe5081b996` -> setup `bcbcdb3edcef4e222aa794d225be0892efe1ec19` -> Wave 1A tip `7f8264f11164d80bbb5e525ce3053e798ab2b8cc`.
- **Actual Routing:** Coordinator `gemini-4-neon-xhigh`, Read-only preflight/verifier `preflight` (`gemini-4-neon-high`), Wave 1A author `w1a` (`gemini-4-neon-medium`, matches prescribed Chat 1A model), `monitor` (`gemini-4-neon-xhigh`). Python 3.12.10 (`.venv\Scripts\python.exe`); Node v22.24.0 installed via `fnm` for CI parity.
- **Commits & Stats:**
  - `bcbcdb3` — setup commit: archived prior roadmap/handoff unchanged (exact Git blob parity `79b3163c`/`85831a1f`), installed kit roadmap/handoff with Wave 2 Gate Correction, appended `D-014` decisions/invariants once, preserved `docs/PERFORMANCE_SCORECARDS_HANDOFF.md` (`5cd38629`) and kit `SHA256SUMS.txt` (10/10 intact) (`6 files, +1293/-408`).
  - `0a8aedc` — Task 1 legacy `9f24a9c` golden characterization & regression baselines (`tests/test_ranking_engine.py`, `tests/test_ranking_store.py`, `tests/test_ranking_e2e_scenarios.py`; `3 files, +494/-0`).
  - `7f8264f` — Task 2 immutable kit fixture installation & zero-`src`-import stdlib oracle (`tests/fixtures/scorecards/{drivers.csv,expected.json,hub.csv,shifts.csv}`, `tests/test_scorecard_fixture.py`; `5 files, +579/-0`).
- **Contract Changes:** None (test & fixture baselines only).
- **Evidence:** `validate_roadmap.py --strict-done docs/ROADMAP.md` PASS (18 chat boundaries, 44 tasks); Task 1 perturbation `--expect-red` proved oracle detection (1 failed / 18 passed); Task 1 P1 PASS (42 passed, 0 skipped); Task 2 P1 PASS (3 passed, 0 skipped, 4 falsifications verified); independent verifier `@preflight` confirmed setup, derived independent canonical oracle (`#9`), and ran `pytest` (45 passed, 0 failed) + `ruff check` + `ruff format --check` PASS; `_receipt.py check --scoped` PASS.
- **Unverified / Carry Forward:** Live Neon PG `0004->0005` migration & full P2 pending later waves (direct non-pooler `LOCAL_DEV_DATABASE_URL` reachability confirmed read-only as PG 18.7).
- **Next Task:** Wave 1 / Chat 1B (Tasks 3–4: `src/performance_models.py` contracts & `src/auth.py`/`src/schedule_manager.py` fail-closed explicit manager auth + logout/demotion scrub).
