# Samsara Schedule & Call-Out Cross-Check

## Purpose

During read-only Samsara CSV Import Preview (Tab 9 -> `Samsara Imports & History`), cross-check accepted CSV 2 shift records against the canonical schedule ledger, verified call-out ledger, and approved time-off requests so Dispatch Managers catch attendance contradictions and missing telemetry before committing—without ever auto-mutating schedules, call-outs, tardies, or performance exceptions (`D-014e`–`D-014h`, `D-015`).

## Requirements

### R-SAMSARA-SCHEDULE-CROSSCHECK-1: Samsara Driving Activity on a Called-Out or Approved-PTO Day

WHEN a Dispatch Manager previews a CSV 2 upload containing an in-window shift row resolved to an active scheduler driver on a PT `shift_date` where that driver has a logged Call-Out (from `call_out_records` or a grid-only `CALLED OUT` slot) or an Approved `time_off` request covering that date, the system SHALL emit a `YELLOW` `PreviewIssue` (`SAMSARA_SHIFT_ON_CALLED_OUT_OR_PTO_DAY`) containing the driver's name, PT date, Samsara drive time, sanitized attendance record summary, and AM/PM half-day context against `policy.shift_midpoint_cutoff_time`.

#### Scenario: Driving on an unexcused or excused call-out day (same half-day)
- **GIVEN** an active scheduler driver has a logged Morning Call-Out (unexcused or excused) on `2026-12-10` in `call_out_records`
- **WHEN** a Dispatch Manager previews a CSV 2 upload with a resolved Morning Samsara shift (PT start before `12:00`) for that driver on `2026-12-10`
- **THEN** the preview includes a `YELLOW` `PreviewIssue` with code `SAMSARA_SHIFT_ON_CALLED_OUT_OR_PTO_DAY` naming the driver, `2026-12-10`, drive duration, sanitized call-out summary (unexcused vs. excused), and same-half-day (`Morning`) context

#### Scenario: Driving on a grid-only call-out slot or Approved PTO day
- **GIVEN** an active scheduler driver has a grid-only `CALLED OUT` slot or an `Approved` `time_off` request covering `2026-12-11`
- **WHEN** a Dispatch Manager previews a CSV 2 upload with a resolved in-window shift for that driver on `2026-12-11`
- **THEN** the preview includes a `YELLOW` `SAMSARA_SHIFT_ON_CALLED_OUT_OR_PTO_DAY` issue referencing the grid-only call-out or Approved PTO status
- **BUT** a `Pending` or `Declined` `time_off` request does NOT trigger this flag

#### Scenario: Opposite half-day context (called out Morning, drove Afternoon)
- **GIVEN** an active scheduler driver has a logged Morning Call-Out on `2026-12-10` and no Afternoon Call-Out
- **WHEN** a Dispatch Manager previews a CSV 2 upload with a resolved Afternoon Samsara shift (PT start at or after `12:00`) for that driver on `2026-12-10`
- **THEN** the preview emits a `YELLOW` `SAMSARA_SHIFT_ON_CALLED_OUT_OR_PTO_DAY` issue whose summary explicitly distinguishes that the driver called out Morning while the Samsara shift occurred in the Afternoon

#### Scenario: Scoped to current upload's in-window CSV 2 rows
- **GIVEN** Driver A already has a committed historical Samsara shift on `2026-12-09` alongside a call-out on `2026-12-09`
- **WHEN** a Dispatch Manager previews a CSV 2 upload containing only Driver B's shifts covering `2026-12-08` through `2026-12-12`
- **THEN** Driver A's unrelated prior-batch DB shift is NOT flagged by Check 1
- **AND** if an overlapping upload re-includes Driver A's `2026-12-09` CSV 2 row (even when unchanged in DB), Check 1 flags it

### R-SAMSARA-SCHEDULE-CROSSCHECK-2: Scheduled Past Shift Missing Samsara Activity

WHEN a Dispatch Manager previews a CSV 2 upload with a covered PT reporting window, for every active scheduler driver with a worked scheduled shift on a date strictly inside that window and strictly before `as_of_date` (`shift_date < effective_as_of`), IF that driver has zero accepted Samsara shifts on that date (considering both newly uploaded accepted shifts and already-committed `SamsaraShiftRecordORM` shifts in the window) AND zero logged Call-Outs AND zero Approved `time_off` requests covering that date, THEN the system SHALL emit a date-level `YELLOW` `PreviewIssue` (`SCHEDULED_SHIFT_MISSING_SAMSARA`) indicating whether that driver had skipped CSV rows or unresolved mapping candidates in the current upload.

#### Scenario: Past scheduled shift missing Samsara activity and absence record
- **GIVEN** an active scheduler driver has a worked scheduled shift on `2026-12-10` (strictly before `as_of_date = 2026-12-15`) and no logged Call-Out or Approved `time_off` on `2026-12-10`
- **WHEN** a Dispatch Manager previews a CSV 2 upload covering `2026-12-08` through `2026-12-14` with no accepted Samsara shift for that driver on `2026-12-10` (neither uploaded nor already committed in DB)
- **THEN** the preview emits one date-level `YELLOW` `SCHEDULED_SHIFT_MISSING_SAMSARA` issue for that driver and date

#### Scenario: Suppressed by Call-Out, Approved PTO, committed DB shift, today/future date, or inactive/archived status
- **GIVEN** an upload covering `2026-12-08` through `2026-12-16` with `as_of_date = 2026-12-15`
- **WHEN** a scheduled shift has a logged Call-Out, an Approved `time_off` request, an already-committed `SamsaraShiftRecordORM` shift on that date, a `shift_date >= 2026-12-15` (today or future), or belongs to an inactive or archived driver
- **THEN** the system does NOT emit `SCHEDULED_SHIFT_MISSING_SAMSARA` for that shift

#### Scenario: Skipped CSV rows or unresolved mapping hint included
- **GIVEN** an active scheduler driver is scheduled on `2026-12-10` and missing accepted Samsara activity on that date
- **WHEN** the current upload contains skipped CSV 2 rows or an unresolved identity mapping candidate associated with that driver's name/identity
- **THEN** the emitted `SCHEDULED_SHIFT_MISSING_SAMSARA` issue explicitly mentions the skipped row or unresolved mapping in its reason/remedy hint

### R-SAMSARA-SCHEDULE-CROSSCHECK-3: Read-Only Advisory Isolation and D-014h Consent Binding

The system MUST keep cross-check evaluation strictly read-only without mutating any database table during preview, and MUST bind emitted cross-check issue IDs and sanitized covered-window schedule, call-out, and approved-PTO state into `_compute_import_preview_fingerprint` so `src/samsara_import_service.py` enforces Yellow explicit acknowledgement and stale-preview revalidation on commit.

#### Scenario: Zero database mutations during preview
- **WHEN** `build_samsara_import_preview_in_session` runs with triggering Check 1 and Check 2 discrepancies
- **THEN** zero rows are inserted, updated, or deleted in `call_out_records`, `tardiness_records`, `performance_exceptions`, `assignment_records`, `swap_requests`, or any Samsara table

#### Scenario: Unacknowledged or stale cross-check preview rejected on commit
- **GIVEN** a preview containing one or more `YELLOW` cross-check issues
- **WHEN** a manager attempts to commit without explicitly acknowledging all `yellow_issue_ids`
- **THEN** `commit_samsara_import_in_session` raises `SamsaraImportAcknowledgementRequiredError`
- **AND** if a call-out, approved PTO, or schedule slot inside the covered window changes before commit, `commit_samsara_import_in_session` raises `SamsaraImportStalePreviewError` with a refreshed preview

### R-SAMSARA-SCHEDULE-CROSSCHECK-4: Fail-Closed Manager Authorization and Privacy Redaction

IF a caller lacks explicit Dispatch Manager authorization (`auth_context` is `None`, unauthenticated, or `Driver`), THEN the system SHALL raise `AuthorizationError` before executing any SQL query, and the system SHALL exclude street addresses, private coaching notes, attendance free-text notes, and unrelated drivers' PII from all cross-check issues, logs, UI text, and batch payloads.

#### Scenario: Non-manager caller blocked before SQL
- **WHEN** `build_samsara_import_preview_in_session` or `load_approved_time_off_dates_in_session` is called with `auth_context=None` or a `Driver` context
- **THEN** the call raises `AuthorizationError` with zero SQL queries executed

#### Scenario: Private notes and addresses scrubbed from outputs
- **GIVEN** a `call_out_records` row containing sensitive medical notes and a CSV 2 row containing a street address
- **WHEN** Check 1 emits a `YELLOW` cross-check issue and the batch is previewed or committed
- **THEN** neither the private call-out note nor the street address appears in any `PreviewIssue`, display row, log entry, or batch `reconciliation_summary_json`

### R-SAMSARA-SCHEDULE-CROSSCHECK-5: Sanitized Batch Receipt Cross-Check Counts

WHEN a Samsara import batch commits atomically via `src/samsara_import_service.py`, the system SHALL record sanitized aggregate cross-check counts (`driving_on_absence_count` and `missing_samsara_count`) inside `SamsaraImportBatchORM.reconciliation_summary_json` with zero database schema migrations and zero driver PII.

#### Scenario: Committed batch records sanitized cross-check counters
- **GIVEN** a reviewed preview with acknowledged cross-check issues (e.g., 1 Check 1 and 2 Check 2 warnings)
- **WHEN** the manager commits the batch
- **THEN** `SamsaraImportBatchORM.reconciliation_summary_json["schedule_cross_check_counts"]` stores `{"driving_on_absence_count": 1, "missing_samsara_count": 2}` with no driver names, notes, or addresses
- **AND** existing 104-shift fixture commit and reversal parity remains unchanged

### R-SAMSARA-SCHEDULE-CROSSCHECK-6: De-Duplicated Cross-Check Preview UI and Quick Follow-Up Shortcuts

WHILE rendering the Import Impact Preview in `src/ui/samsara_import_view.py`, the system SHALL include cross-check warnings in `yellow_count`, `yellow_issue_ids`, the top severity banner, and the Yellow consent checkbox, while rendering cross-check items exclusively in a grouped **"Schedule & Call-Out Cross-Check"** section (never duplicated in the generic Yellow issues table), providing a default compact Quick Follow-Up bar with a toggle for per-driver 1-click Scorecard/Exceptions shortcuts and keeping all widget keys strictly prefixed with `samsara_`.

#### Scenario: Zero duplication between generic Yellow table and Cross-Check section
- **GIVEN** a preview containing 1 CSV reconciliation Yellow warning and 2 cross-check Yellow warnings (1 Check 1, 1 Check 2)
- **WHEN** `build_samsara_preview_display_model` and `_render_three_tier_preview_section` render the preview
- **THEN** `yellow_count` and the consent checkbox reflect all 3 Yellow warnings
- **AND** the generic Yellow table displays only the 1 non-cross-check warning with a caption referencing the 2 cross-check warnings below
- **AND** the dedicated **"Schedule & Call-Out Cross-Check"** section displays the 2 items grouped into *Samsara Shift on Called-Out / PTO Day* and *Scheduled Shift Missing Samsara Data*

#### Scenario: Quick Follow-Up bar default, per-driver toggle, and session key purge
- **GIVEN** one or more active drivers appear in the Cross-Check section
- **WHEN** the manager uses the default compact Quick Follow-Up bar or toggles the per-driver 1-click shortcut view and clicks Scorecard or Performance Exceptions
- **THEN** `request_performance_navigation` queues a validated Manager-only target for that driver and covered window
- **AND** every created widget/session key begins with `samsara_` so manager logout and role downgrade purge all cross-check UI state cleanly
