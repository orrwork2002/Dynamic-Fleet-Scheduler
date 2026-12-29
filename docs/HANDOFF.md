# Samsara Import ↔ Schedule & Call-Out Cross-Check · Milestone Handoff

**Branch:** `feat/samsara-schedule-crosscheck` (branched from sanitized `main` at `aa64437`).
**Prior Milestone Archive:** [ROADMAP-scorecards-aa64437.md](archive/ROADMAP-scorecards-aa64437.md) · [HANDOFF-scorecards-aa64437.md](archive/HANDOFF-scorecards-aa64437.md).

## Planning & Spec Freeze (Pre-Wave 1)
- **Locked Decisions (`D-015` in `docs/DECISIONS.md`):**
  - Both Check 1 (`SAMSARA_SHIFT_ON_CALLED_OUT_OR_PTO_DAY`) and Check 2 (`SCHEDULED_SHIFT_MISSING_SAMSARA`) are **`YELLOW` · Review & Acknowledge** issues bound into `_compute_import_preview_fingerprint` alongside sanitized covered-window schedule/call-out/approved-PTO state.
  - Check 1 evaluates all resolved active-driver shifts in the current upload's in-window CSV 2 rows (inserts, updates, and overlapping unchanged rows) and always reports AM/PM half-day context (`12:00 PT` cutoff) without opposite-half-day suppression.
  - Check 2 evaluates date-level presence across dates strictly inside the uploaded CSV 2 reporting window and strictly `< effective_as_of` PT (`get_hub_today()`), considering both uploaded accepted shifts and already-committed DB shifts, and notes skipped rows or unresolved mappings.
  - Preview UI (`src/ui/samsara_import_view.py`) uses **Option A (Dedicated Section Only)**: cross-check warnings count toward `yellow_count` and the Yellow consent checkbox, render exclusively in the grouped "Schedule & Call-Out Cross-Check" section (no duplicate rows in the generic Yellow table), and default to a compact Quick Follow-Up bar with a toggle for per-driver 1-click Scorecard/Exceptions shortcuts (`samsara_*` keys only).
  - Batch commits save sanitized `schedule_cross_check_counts` (`driving_on_absence_count`, `missing_samsara_count`) in `SamsaraImportBatchORM.reconciliation_summary_json` with zero PII and zero Alembic migrations.
- **Files Prepared:** `docs/specs/samsara-schedule-crosscheck.md`, `docs/ROADMAP.md`, `docs/INVARIANTS.md`, `docs/DECISIONS.md`, `docs/HANDOFF.md`, and archived prior `ROADMAP.md`/`HANDOFF.md`.
- **Plan-Time Preflight:** `ruff format --check` clean on all 8 existing target `.py` files (0 format prep commits needed); `validate_roadmap.py` and `spec_check.py` run before commit.
- **Next Authorized Step:** Start a fresh chat on `feat/samsara-schedule-crosscheck` using the **Wave 1** launcher in `docs/ROADMAP.md` (Tasks 1–3, `Gemini 4 Neon (Medium)`). Stop before merging to `main`, pushing to any remote, or touching production Neon.
