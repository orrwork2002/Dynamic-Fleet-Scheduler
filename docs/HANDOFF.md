# Weighted Driver Ranking & Excused Attendance — Milestone Handoff Log

- **Milestone:** Weighted Driver Ranking, Dynamic Reliability Bounds, Streamlined Excused Attendance & Draft Comparison Visual Clarity
- **Target Branch:** `feat/driver-rankings-excused-attendance` *(to be cut from `main` in Wave 1 / Chat 1A)*
- **Prior Milestone Archive:** Interactive Schedule Board Waves 1–6 archived in [HANDOFF-interactive-board-waves-1-3.md](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/docs/archive/HANDOFF-interactive-board-waves-1-3.md) and [HANDOFF-interactive-board-waves-4-6.md](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/docs/archive/HANDOFF-interactive-board-waves-4-6.md).
- **Status:** Planning complete (`docs/ROADMAP.md` validated cleanly on `main`); owner confirmed `D-013a` (maximize vehicle utilization via soft `eff_max_wkly` spillover up to hard `base_max_wkly`), ready for single-`/goal` end-to-end execution starting from Wave 1 / Task 1.
- **Confirmed & Active Policy Decisions (`docs/DECISIONS.md` `D-013`):**
  - `D-013a` *(Confirmed 2026-12-21)*: Hard weekly cap stays `max(base_max_wkly, locked_w)`; Tier 2 `eff_max_wkly` is enforced as a `-180_000` soft cap strictly below coverage (`-10_000_000`) and weekend rest (`-250_000`) so vehicle utilization is always maximized before opening seats.
  - `D-013b`: Strict waterfall for Phase C surplus & Phase D grounding cuts.
  - `D-013c`: Manual override pins rank only; `policy.enabled and config.use_rank_priority_mode` precedence; `policy.enabled=True` with reclassification banner.
  - `D-013d`: Ranking attendance cutoff `include_future_cycle_days=False` through `get_hub_today()`.

---
*(Append ~100–150 word delta per completed chat below, including actual model used, changed files, per-commit `+ins/-del` stats, commit SHA, checks run and counts, and any open follow-ups.)*
