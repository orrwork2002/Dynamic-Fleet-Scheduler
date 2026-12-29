# Samsara Import ↔ Schedule & Call-Out Cross-Check · Execution Roadmap

**Branch:** `feat/samsara-schedule-crosscheck` from sanitized `main` (`aa64437`), ready to port to `seattle/main` after owner sign-off. **ADR:** `D-015` (Draft in [docs/DECISIONS.md](DECISIONS.md)) · **Capability Spec:** [docs/specs/samsara-schedule-crosscheck.md](specs/samsara-schedule-crosscheck.md) · **Prior Roadmap:** [docs/archive/ROADMAP-scorecards-aa64437.md](archive/ROADMAP-scorecards-aa64437.md) · **Prior Handoff:** [docs/archive/HANDOFF-scorecards-aa64437.md](archive/HANDOFF-scorecards-aa64437.md).

## Spec Changes

- **R-SAMSARA-SCHEDULE-CROSSCHECK-1** *(add)*: Emit a `YELLOW` `SAMSARA_SHIFT_ON_CALLED_OUT_OR_PTO_DAY` issue for any in-window CSV 2 shift resolved to an active scheduler driver on a PT date with a DB/grid Call-Out or Approved `time_off`, including AM/PM shift context and sanitized attendance summary.
- **R-SAMSARA-SCHEDULE-CROSSCHECK-2** *(add)*: Emit a date-level `YELLOW` `SCHEDULED_SHIFT_MISSING_SAMSARA` issue for any active scheduler driver's past (`shift_date < effective_as_of`) worked scheduled shift inside the CSV 2 reporting window lacking both accepted Samsara shifts (uploaded or DB-committed) and Call-Out/Approved `time_off`, noting skipped rows or unresolved mappings.
- **R-SAMSARA-SCHEDULE-CROSSCHECK-3** *(add)*: Keep cross-check evaluation strictly read-only with zero DB mutations and bind emitted cross-check issues plus sanitized covered-window schedule/call-out/PTO state into `_compute_import_preview_fingerprint` for `D-014h` acknowledgement and stale-preview revalidation.
- **R-SAMSARA-SCHEDULE-CROSSCHECK-4** *(add)*: Enforce fail-closed `require_explicit_manager(auth_context)` before any SQL and scrub street addresses, private notes, and unrelated drivers' PII from all cross-check issues, logs, UI strings, and batch receipts.
- **R-SAMSARA-SCHEDULE-CROSSCHECK-5** *(add)*: Persist sanitized aggregate cross-check counts (`driving_on_absence_count`, `missing_samsara_count`) in `SamsaraImportBatchORM.reconciliation_summary_json` on commit with zero schema migrations.
- **R-SAMSARA-SCHEDULE-CROSSCHECK-6** *(add)*: Surface cross-check warnings in `yellow_count` and the Yellow consent gate while rendering them exclusively in a grouped "Schedule & Call-Out Cross-Check" preview section with a default compact Quick Follow-Up bar, a toggle for per-driver 1-click shortcuts, and `samsara_*`-prefixed widget keys.

## Acceptance Checks

- **A1:** Uploading a CSV 2 shift on an unexcused call-out day, excused call-out day, grid-only call-out day, or Approved PTO day flags `YELLOW` with AM/PM half-day context and sanitized attendance summary, without flagging unrelated prior-batch DB shifts. — *Try:* Preview a CSV 2 file with shifts matching DB call-outs (same and opposite half-days), grid-only `CALLED OUT`, and Approved vs. Pending PTO; verify Yellow issues and zero DB writes. — *Spec:* R-SAMSARA-SCHEDULE-CROSSCHECK-1, R-SAMSARA-SCHEDULE-CROSSCHECK-3
- **A2:** A past scheduled shift inside the upload window missing Samsara data, Call-Out, and Approved PTO flags `YELLOW` (with skip/mapping hint when applicable), while logged call-outs, Approved PTO, committed DB shifts, today/future dates, and inactive/archived drivers never false-alarm. — *Try:* Preview a window spanning past dates, today, and future dates with mixed call-outs, PTO, prior DB shifts, and skipped rows; verify exact Check 2 flags. — *Spec:* R-SAMSARA-SCHEDULE-CROSSCHECK-2
- **A3:** Cross-check warnings enforce `D-014h` Yellow acknowledgement and stale-preview revalidation, reject non-manager callers with zero SQL, and leak zero addresses or private notes. — *Try:* Attempt commit unacknowledged, mutate a call-out/PTO/schedule slot between preview and commit, invoke preview as `None`/`Driver`, and scan payloads/logs for seeded address/note canaries. — *Spec:* R-SAMSARA-SCHEDULE-CROSSCHECK-3, R-SAMSARA-SCHEDULE-CROSSCHECK-4
- **A4:** Committing an acknowledged batch writes sanitized `schedule_cross_check_counts` into `reconciliation_summary_json` with zero migrations and unchanged 104-shift fixture commit/reversal parity. — *Try:* Commit an acknowledged batch and inspect `SamsaraImportBatchORM.reconciliation_summary_json`, then run the 104-shift fixture preview/commit/reversal suite. — *Spec:* R-SAMSARA-SCHEDULE-CROSSCHECK-5
- **A5:** Tab 9 Import Impact Preview renders cross-check flags exclusively in the grouped "Schedule & Call-Out Cross-Check" section (zero duplication in the generic Yellow table), keeps `yellow_count` and consent checkbox consistent, and offers both the compact Quick Follow-Up bar and toggleable per-driver 1-click Scorecard/Exceptions shortcuts under `samsara_*` keys. — *Try:* Render a preview with mixed CSV and cross-check Yellow warnings, trigger Scorecard/Exceptions shortcuts in both layouts, and verify logout/demotion clears all `samsara_*` keys. — *Spec:* R-SAMSARA-SCHEDULE-CROSSCHECK-6

## Roles & Access Control

| Role | Allowed on Cross-Check & Preview Surfaces | Denied (Server-Enforced) |
|---|---|---|
| **Unauthenticated / `None`** | None | Preview, approved-PTO loader, commit, and UI render raise `AuthorizationError` before SQL |
| **Driver** | None | Preview, approved-PTO loader, commit, and UI render raise `AuthorizationError` before SQL; logout/demotion purges all `samsara_*` keys |
| **Dispatch Manager** | Read-only preview cross-checks, Yellow ack + commit, batch receipt counts, Tab 9 Scorecard/Exceptions shortcuts | Cannot bypass RED blocks, unacknowledged YELLOW flags, or stale `preview_fingerprint` |

## Audit Coverage

Planning inspection at sanitized `main` (`aa64437`) verified:
- **Seam grep across `src/`, `src/ui/`, and `app.py`:** `load_schedule_and_attendance_in_session` (`src/schedule_ledger_store.py`, 0 reverse imports), `_build_swap_cancellation_query` / `_extract_swap_cancellations_for_window` (`src/performance_store.py:1562-1750`), `shift_midpoint_cutoff_time` (`src/performance_engine.py:1435`), `_compute_import_preview_fingerprint` (`src/samsara_preview.py:1656`), `_build_sanitized_reconciliation_payload` (`src/samsara_import_service.py:423`), `request_performance_navigation` (`src/ui/performance_tab.py:140`), and `samsara_` prefix purge (`src/auth.py:126-149`).
- **Format preflight:** `ruff format --check` passed on all 8 existing target `.py` files (`src/schedule_ledger_store.py`, `src/performance_store.py`, `src/samsara_preview.py`, `src/samsara_import_service.py`, `src/ui/samsara_import_view.py`, `tests/test_samsara_preview.py`, `tests/test_samsara_commit.py`, `tests/test_samsara_import_view.py`); zero format prep commits needed.
- **Unmodified boundaries:** `alembic/`, `src/database.py`, `src/samsara_csv.py`, and frontend assets under `src/ui/interactive_board/` remain untouched.

## Wave 1: Cross-Check Engine, Consent Binding, Audit Receipt & Preview UI (Sequential — 1 chat)

**Model:** Gemini 4 Neon (Medium) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Execute Wave 1 / Tasks 1–3 from @docs/ROADMAP.md following @docs/INVARIANTS.md and @docs/HANDOFF.md.
Run Stage 1 and commit each concern. At handoff, run Stage 2 (`--full-suite`) and `_evidence.py check` if this chat closes the milestone or delivers a high-risk/high-importance change, planned or discovered. Use `--reuse-stage2` only for inputs covered by the evidence. Record results in @docs/HANDOFF.md and commit.
```

### Task 1: Shared Approved-PTO Loader & Preview Cross-Check Engine with D-014h Binding
- **Model:** Gemini 4 Neon (Medium) — delicate auth/DB read seam and `D-014h` SHA-256 preview-fingerprint contract across `performance_store.py`, `schedule_ledger_store.py`, and `samsara_preview.py`.
- **Files:** [docs/specs/samsara-schedule-crosscheck.md](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/docs/specs/samsara-schedule-crosscheck.md) *(edit — R-1..R-4 scenarios)*, [src/performance_store.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/performance_store.py) *(edit — approved-PTO reader)*, [src/samsara_preview.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/samsara_preview.py) *(edit — cross-check engine & fingerprint)*, [tests/test_samsara_preview.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_samsara_preview.py) *(edit — cross-check preview tests)*
- **Closes:** D-015-Check1, D-015-Check2, D-015-Binding
- **Serves:** A1, A2, A3
- **Outcome & Guardrails:** Read-only preview emits `YELLOW` Check 1 and past-only date-level Check 2 issues via canonical schedule/call-out/PTO loaders and binds issues plus sanitized ledger facts into `preview_fingerprint`; follows `docs/INVARIANTS.md`.
- **Verification:** Red proof via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_samsara_preview.py`, then Stage 1 via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/performance_store.py src/samsara_preview.py tests/test_samsara_preview.py` (high-risk `D-014h` fingerprint/RBAC change — requires Stage 2 at chat handoff).

### Task 2: Commit Revalidation Parity & Sanitized Batch Receipt Cross-Check Counts
- **Model:** Gemini 4 Hydrogen (High) — spec-driven service payload addition and async SQLite commit/stale-preview tests following the existing `samsara_import_service.py` pattern.
- **Files:** [docs/specs/samsara-schedule-crosscheck.md](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/docs/specs/samsara-schedule-crosscheck.md) *(edit — R-3, R-5 scenarios)*, [src/samsara_import_service.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/samsara_import_service.py) *(edit — batch receipt counts)*, [tests/test_samsara_commit.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_samsara_commit.py) *(edit — commit & stale-preview tests)*
- **Closes:** D-015-Commit, D-015-Receipt
- **Serves:** A3, A4
- **Outcome & Guardrails:** Committed batches persist PII-free `schedule_cross_check_counts` (`driving_on_absence_count`, `missing_samsara_count`) in `reconciliation_summary_json` while `prepare_guarded_import_commit_in_session` rejects unacknowledged or stale cross-check previews under `D-008` lock order; follows `docs/INVARIANTS.md`.
- **Verification:** Red proof via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_samsara_commit.py`, then Stage 1 via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/samsara_import_service.py tests/test_samsara_commit.py`.

### Task 3: De-Duplicated Cross-Check Preview Section & Quick Follow-Up Shortcuts UI
- **Model:** Gemini 4 Hydrogen (High) — spec-driven Streamlit preview UI extension following existing `samsara_import_view.py` and `request_performance_navigation` patterns.
- **Files:** [docs/specs/samsara-schedule-crosscheck.md](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/docs/specs/samsara-schedule-crosscheck.md) *(edit — R-6 scenarios)*, [src/ui/samsara_import_view.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/src/ui/samsara_import_view.py) *(edit — Cross-Check section & shortcuts)*, [tests/test_samsara_import_view.py](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/tests/test_samsara_import_view.py) *(edit — preview UI & key-purge tests)*
- **Closes:** D-015-UI
- **Serves:** A5
- **Outcome & Guardrails:** Import Impact Preview renders cross-check warnings exclusively in a grouped "Schedule & Call-Out Cross-Check" section (keeping `yellow_count` and consent checkbox inclusive), with a compact Quick Follow-Up bar, per-driver shortcut toggle, and `samsara_*` widget keys; follows `docs/INVARIANTS.md`.
- **Verification:** Red proof via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --expect-red tests/test_samsara_import_view.py`, then Stage 1 via `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" src/ui/samsara_import_view.py tests/test_samsara_import_view.py`, followed by chat-handoff Stage 2 (`run_checks.py --full-suite --security --format-check` on all branch-changed `.py` files + `_evidence.py check` + `spec_check.py --roadmap docs/ROADMAP.md --base main`).
- **Handoff:** All Wave 1 commits pass Stage 2 (`--full-suite --security --format-check`), `_evidence.py check`, `_receipt.py check --scoped`, and `spec_check.py`, with `docs/HANDOFF.md` updated and committed.

## Wave 2: Independent Verification Gate & Final Review (Sequential — 1 chat)

**Model:** Gemini 4 Neon (High) *(Fresh chat)*

```text
First run `python -B "$HOME/repos/agy-config/dev-kit/hooks/_receipt.py" check --scoped`; if it exits non-zero, stop and report its output.
Run read-only adversarial-code-review on commits main..HEAD using only @docs/ROADMAP.md and @docs/INVARIANTS.md, taking the first-pass diff from `blind_diff.py main`; run Stage 2 yourself without `--reuse-stage2`, confirm `_evidence.py check`, and end with Ship/Block.
```

### Task 4: Read-Only Adversarial Code Review & Final Stage 2 Proof
- **Model:** Gemini 4 Neon (High) — required independent read-only final review tier (`rank >= Neon (High)`) verifying RBAC, privacy, `D-014h` consent binding, and spec compliance.
- **Files:** [docs/ROADMAP.md](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/docs/ROADMAP.md) *(read — acceptance & spec map)*, [docs/INVARIANTS.md](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/docs/INVARIANTS.md) *(read — invariants)*, [docs/specs/samsara-schedule-crosscheck.md](file:///c:/Dynamic-Fleet-Scheduler-local/Dynamic-Fleet-Scheduler-local/docs/specs/samsara-schedule-crosscheck.md) *(read — EARS requirements)*
- **Closes:** D-015-Review
- **Serves:** A1, A2, A3, A4, A5
- **Outcome & Guardrails:** Independent blind-diff audit confirms zero DB writes in preview, fail-closed 0-SQL RBAC, zero PII/address leaks, `D-014h` fingerprint/commit integrity, and full EARS spec parity before owner `A1`–`A5` walkthrough; follows `docs/INVARIANTS.md`.
- **Verification:** Run `spec_check.py --roadmap docs/ROADMAP.md --base main`, `python -B "$HOME/repos/agy-config/dev-kit/skills/verify-python-build/scripts/run_checks.py" --full-suite --security --format-check src/performance_store.py src/samsara_preview.py src/samsara_import_service.py src/ui/samsara_import_view.py tests/test_samsara_preview.py tests/test_samsara_commit.py tests/test_samsara_import_view.py` (no `--reuse-stage2`), and `python -B "$HOME/repos/agy-config/dev-kit/hooks/_evidence.py" check`; emit Ship/Block verdict (stop before merging to `main` or pushing).
- **Handoff:** Advisory `Ship` verdict recorded; owner verifies `A1`–`A5` and logs `Owner sign-off: <date> — A1–A5 pass` in `docs/HANDOFF.md` before merging to `main` or porting to `seattle/main`.

## Wave Execution & Fresh-Chat Map

| Wave / Chat | Tasks | Mode | Gemini Model | Handoff Boundary |
|---|---|---|---|---|
| Wave 1 | Tasks 1–3 | sequential chat | Gemini 4 Neon (Medium) | Stage 2 (`--full-suite --security --format-check` + `_evidence.py check` + `spec_check.py`; triggers: `D-014h` consent contract, RBAC & milestone feature completion) |
| Wave 2 | Task 4 | isolated chat | Gemini 4 Neon (High) | Stage 2 (fresh run without `--reuse-stage2` + `_evidence.py check` + `spec_check.py`; trigger: final read-only `adversarial-code-review`) |
