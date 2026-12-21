# Weighted Driver Ranking & Excused Attendance — Milestone Handoff Log

- **Milestone:** Weighted Driver Ranking, Dynamic Reliability Bounds, Streamlined Excused Attendance & Draft Comparison Visual Clarity
- **Target Branch:** `feat/driver-rankings-excused-attendance` *(to be cut from `main` in Wave 1 / Chat 1A)*
- **Prior Milestone Archive:** Interactive Schedule Board Waves 1–6 archived in [HANDOFF-interactive-board-waves-1-3.md](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/docs/archive/HANDOFF-interactive-board-waves-1-3.md) and [HANDOFF-interactive-board-waves-4-6.md](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/docs/archive/HANDOFF-interactive-board-waves-4-6.md).
- **Status:** Planning complete (`docs/ROADMAP.md` validated cleanly on `main`); ready for owner review of Draft `D-013` sub-decisions (`D-013a`–`D-013d`) and Wave 1 / Chat 1A kickoff.
- **Pending Owner Decisions (`docs/DECISIONS.md` Draft `D-013`):**
  - `D-013a`: Hard `eff_max_wkly` cap vs. soft spillover (`-500_000`) under fleet shortage *(default: Hard cap per plan)*.
  - `D-013b`: Strict waterfall vs. round-robin for Phase C surplus & Phase D grounding cuts *(default: Strict waterfall)*.
  - `D-013c`: Manual override pins rank only; `policy.enabled and config.use_rank_priority_mode` precedence; post-migration `policy.enabled=True` vs. opt-in `False` *(default: `True` with reclassification banner)*.
  - `D-013d`: Ranking attendance cutoff `include_future_cycle_days=False` through `get_hub_today()` *(default: `False`)*.

---
*(Append ~100–150 word delta per completed chat below, including actual model used, changed files, per-commit `+ins/-del` stats, commit SHA, checks run and counts, and any open follow-ups.)*
