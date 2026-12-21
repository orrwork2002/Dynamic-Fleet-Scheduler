# Weighted Driver Ranking & Excused Attendance — Milestone Handoff Log

- **Milestone:** Weighted Driver Ranking, Dynamic Reliability Bounds, Streamlined Excused Attendance & Draft Comparison Visual Clarity
- **Target Branch:** `feat/driver-rankings-excused-attendance` *(to be cut from `main` in Wave 1 / Chat 1A)*
- **Prior Milestone Archive:** Interactive Schedule Board Waves 1–6 archived in [HANDOFF-interactive-board-waves-1-3.md](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/docs/archive/HANDOFF-interactive-board-waves-1-3.md) and [HANDOFF-interactive-board-waves-4-6.md](file:///c:/Users/yoyoy/swarm_projects/DriverRanking/docs/archive/HANDOFF-interactive-board-waves-4-6.md).
- **Status:** Planning complete (`docs/ROADMAP.md` validated cleanly on `main`); owner confirmed `D-013a` (maximize vehicle utilization via soft `eff_max_wkly` spillover up to hard `base_max_wkly`), ready for single-`/goal` end-to-end execution starting from Wave 1 / Task 1.
- **Confirmed & Active Policy Decisions (`docs/DECISIONS.md` `D-013`):**
  - `D-013a` *(Confirmed 2026-12-21)*: Hard weekly cap stays `max(base_max_wkly, locked_w)`; Tier 2 `eff_max_wkly` is enforced as a `-180_000` soft cap strictly below coverage (`-10_000_000`) and weekend rest (`-250_000`) so vehicle utilization is always maximized before opening seats.
  - `D-013b`: Strict waterfall for Phase C surplus & Phase D grounding cuts.
  - `D-013c`: Manual override pins rank only; `policy.enabled and config.use_rank_priority_mode` precedence; `policy.enabled=True` with reclassification banner.
  - `D-013d`: Ranking attendance cutoff `include_future_cycle_days=False` through `get_hub_today()`.

---
*(Append ~100–150 word delta per completed chat below, including actual model used, changed files, per-commit `+ins/-del` stats, commit SHA, checks run and counts, and any open follow-ups.)*

### Wave 1 Complete — Branch Setup, Domain/ORM Schema & Alembic Migration `0004` (Tasks 1–2)
- **Models & Routing:** Task 1 (`rank-neon`, `gemini-4-neon-medium`, 23/23 turns), Task 2 (`mig-neon-hi`, `gemini-4-neon-high`, 25/25 turns), read-only verifier (`scope-carbon`, `gemini-4-carbon-medium`), coordinator (`gemini-4-neon-xhigh`) — all verified `ROUTING PASS`.
- **Commits & Stats (`feat/driver-rankings-excused-attendance`, cut from `main` `746107922966`):**
  - `c6e73574c57b` — `style: format legacy models, database, and persistence tests` (`3 files, +333/-97`, AST-identical)
  - `078937f9e3f9` — `feat(schema): add hard_min_wkly, rank solver config, excused parity, and normalized ranking ORM tables` (`3 files, +788/-1`)
  - `76483fd58348` — `style: format legacy migration tests` (`2 files, +1049/-332`, AST-identical)
  - `e7685acaf861` — `feat(migrations): add reversible Alembic 0004 for driver rankings and excused attendance` (`3 files, +1462/-23`)
- **Verification & Gates:** Task 1 Red (`5 failed`) → Green Stage 1 (`15 passed`, 553 → 558); Task 2 Red (`4 failed`) → Python Stage 2 (`546 passed, 15 skipped`, 553 → 561, offline PG SQL + SQLite `0003→0004→0003→0004` backfill/reversibility verified; live PostgreSQL skipped/unverified per trial boundaries); `_evidence.py check` & `_receipt.py check --scoped` PASS.

### Wave 2 Complete — Pure Ranking Engine, Manager-Only Async Ranking Store & Logout Purge (Tasks 3–4)
- **Models & Routing:** Task 3 (`rank-neon`, `gemini-4-neon-medium`, 35/35 cumulative turns), Task 4 (`store-neon-hi`, `gemini-4-neon-high`, 23/23 turns), read-only verifier (`scope-carbon`, `gemini-4-carbon-medium`), coordinator (`gemini-4-neon-xhigh`) — all verified `ROUTING PASS`.
- **Commits & Stats (`feat/driver-rankings-excused-attendance`, after Wave 1 handoff `084294f91b1f`):**
  - `d485a495a96d` — `feat(ranking): implement pure weighted ranking engine, Two-Tier bounds, and safe CSV I/O` (`2 files, +1233/-0`)
  - `3865d4118b8b` — `feat(ranking): add Manager-only async ranking store and logout session purge` (`5 files, +2796/-0`)
- **Verification & Gates:** Task 3 Green Stage 1 (`10 passed`, 553 → 571, zero `streamlit`/DB imports); Task 4 Red (`1 failed` in `tests/test_auth.py`) → Python Stage 2 (`568 passed, 15 skipped`, 553 → 583; live PG skipped/unverified; RBAC allowed/denied across `None`/Unauthenticated/Driver/Manager, roster-reload `delete(DriverProfileORM)` survival, foreign-thread `_bg_loop` DB snapshot evaluation, dual logout purge); `_evidence.py check` & `_receipt.py check --scoped` PASS.
- **Wave 3 Track A Follow-Up Note:** Unwrap `archive_map.get("snapshots")` (per `src/state_persistence.py:511,1017`) and verify real archive snapshots in Task 6 `compute_live_ranking_snapshots_db`.

### Wave 3 Pre-Merge Checkpoint — Verified Track Tips Ready for Sequential Join
- **Wave 3 Base SHA:** `6684f64971980a2ef0e25d6b7392aeabcfdce4d7` (`feat/driver-rankings-excused-attendance`)
- **Cleared Track A Tip (`attendance`, `gemini-4-neon-medium`, `swarm-attendance-2eec797e`):** `4642dc15b45f5477f1d7f1f9b698f4e236e931d5` (1 verifier-directed correction; 7 owned files; frozen-contract diff empty; Task 6 Stage 2 & `_evidence.py check` PASS; 50/50 turns `ROUTING PASS`).
- **Cleared Track B Tip (`solver`, `gemini-4-carbon-medium`, `swarm-solver-f6d38472`):** `24d44a333d17d0899b024e8cdaf5a90fd106eeef` (0 retries; 4 owned files; frozen-contract diff empty; Stage 1 & benchmark PASS; 39/39 turns `ROUTING PASS`).
- **Verified By:** `@verifier` (`gemini-4-neon-xhigh`, 42/42 turns `ROUTING PASS`, board `#36`). Proceeding to sequential merge into `feat/driver-rankings-excused-attendance` and integrated Python Stage 2.
