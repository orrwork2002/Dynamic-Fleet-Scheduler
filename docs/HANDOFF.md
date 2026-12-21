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
