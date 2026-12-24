# Driver performance scorecards · Recovery handoff

**Wave 4B acceptance is on hold.** This amendment records the pause at `b4c996aac28bac03ad166af3a5c8f32f8ce87f8c` on `feat/driver-performance-scorecards`. It supersedes the proposed Task 19 dispatch in the [preserved handoff draft](archive/HANDOFF-scorecards-b4c996a.md). Board posts 55–58 take precedence over the earlier pass in post 54.

| Checkpoint | What to keep |
|---|---|
| `62eecbb` | Original base for all branch checks, final proof and blind review |
| `43f5291` | Accepted through Task 15, including the Wave 2 gate correction and serialized Wave 3 |
| `6732932`, `851a669`, `b4c996a` | Retain Tasks 16–18. The original Python run passed 798 tests with 19 skips. That evidence predates the repairs. |
| Task 19 | Unstarted at the hold. Do not open until 4B is independently accepted. |

## Next authorized work after explicit resume

Use [ROADMAP.md](ROADMAP.md) and the [assignment table](SCORECARD_STEPS.md). Begin with the first unverified row at R01. Reproduce a same-day exception moving from shift A to B in an isolated database. Exactly one shift must remain eligible. Continue in order, preserving all task proofs and public contracts. Keep worker changes, verification and coordinator handoffs separate.

At the 4B exit, map each finding from board post 58 to a repair SHA and evidence. Confirm shared schedule facts, time and actor ownership, logging without private data, bounded reads, legacy comparisons and manager denials. Require fresh P2, evidence and scoped receipts on the repaired code. Record unresolved blockers explicitly. No acceptance, release, activation or deployment is implied.

## Execution log

Append the observed step IDs and accepted tips, change counts, actual models, relevant paths, contracts, test results, skipped gates, open risks and next row. Retain the original Goal through Task 43. A10 stays open for the owner and Task 44 requires a separately initiated blind review.

### Wave 4B Recovery · Group 1 (`R01–R03`, Exceptions & Natural-Key Reclassification — 4B Hold Active)
- **Range:** Docs amendment `90c6c413cf05df1a26aa60f5ed8b5ce2840c9da7` -> `debeea02b3df2dd545c5d161a88d1900980c5ceb`.
- **Actual Routing:** Author `r-exc` (`gemini-4-neon-high`, retired after 3 rows), independent read-only verifier `r-verifier` (`gemini-4-neon-high`), coordinator `gemini-4-neon-xhigh`.
- **Accepted Commits & Fingerprints:**
  - `765ecda` (**R01**): refresh `logical_shift_key` on omitted-key `linked_shift_record_id` relink (`src/performance_store.py` +1/-1, `tests/test_performance_exceptions.py` +117/-0; `diff=2b653898...`; Red proof `AssertionError: assert 0 == 1` before reading `R01-fix.patch`; P1 11 passed).
  - `8a56038` (**R02**): consolidate `_resolve_exception_shift_link_in_session` rejecting contradictory `(id, key)` pairs, blank explicit keys, wrong driver, and missing parent atomically before ORM mutation while preserving key-only survival (`src/performance_store.py` +84/-58, `tests/test_performance_exceptions.py` +203/-0; `diff=f045fab5...`; Red proof `DID NOT RAISE ValueError`; P1 12 passed).
  - `839f556` (docs): applied `cohesion.patch` to `docs/ROADMAP.md` & `docs/SCORECARD_STEPS.md` (`2 files, +7/-7`, `validate_roadmap.py --strict-done` PASS).
  - `debeea0` (**R03**): dual-engine SQLite natural-key (`record_id=None`) reclassification proof for both `callout` (existing + grid-only materialization) and `tardiness`, single owning row, `0` duplicate exceptions, stale `PerformanceConflictError`, and fail-closed RBAC (`tests/test_performance_exceptions.py` +280/-0; `src/performance_service.py` untouched per R03; `diff=9e7cf597...`; P1 13 passed).
- **Group 1 P2 Gate (`debeea02b3df`, 34 `.py` targets vs `62eecbbdfd`):** `run_checks.py --full-suite --security --format-check` **PASS** (**801 passed, 19 skipped**, `691 -> 820`, compile/import(10)/ruff/format/security/mypy PASS); `_evidence.py check` PASS; `_receipt.py check --scoped` PASS (`35 branch changes verified`).
- **Open Risks / Hold Status:** Wave 4B remains HELD pending Groups 2–6 (`R04–R15`) and full `#58` finding-by-finding exit audit. 19 opt-in live Neon PG tests skipped during local P2.
- **Next Row:** **R04** (Group 2: `R04–R05`, fresh author `r-helpers` `gemini-4-neon-high` — unify manager actor attribution in `src/auth.py` for `src/ranking_store.py` & `src/performance_store.py`).

### Wave 4B Recovery · Group 2 (`R04–R05`, Shared Helpers — 4B Hold Active)
- **Range:** `92082786d02bab5fcb9569c17f6d5283a3e51ec4` -> `79654fe4e7e151e13426f6bfb70e0f8139c34df1`.
- **Actual Routing:** Fresh author `r-helpers` (`gemini-4-neon-high`, retired after Group 2), independent read-only verifier `r-verifier` (`gemini-4-neon-high`), coordinator `gemini-4-neon-xhigh`.
- **Accepted Commits & Fingerprints:**
  - `722c9bc` (**R04**): canonical `format_manager_actor` (`MAX_MANAGER_ACTOR_LEN=128`, `DEFAULT_MANAGER_ACTOR="manager"`) in `src/auth.py` reused across `src/ranking_store.py` and `src/performance_store.py` (0 remaining `_actor_from_ctx` copies; `app +33, test +307, removed=30`, `diff=047cb1da...`; Red proof + P1 88 passed).
  - `79654fe` (**R05**): pure stdlib leaf `src/attendance_time.py` (`coerce_db_utc_datetime`, `normalize_aware_utc_datetime`) adopted across `src/attendance_service.py`, `src/swap_routes.py`, and `src/performance_store.py` (0 remaining duplicate copies; `app +86, test +299, removed=123`, `diff=c1532f64...`; Red proof + P1 123 passed incl. Task 14/15 suites).
- **Group 2 P2 Gate (`79654fe4e7e1`, 36 `.py` targets vs `62eecbbdfd`):** `run_checks.py --full-suite --security --format-check` **PASS** (**806 passed, 19 skipped**, `691 -> 825`, compile/import(12)/ruff/format/security/mypy PASS); `_evidence.py check` PASS; `_receipt.py check --scoped` PASS (`37 branch changes verified`).
- **Open Risks / Hold Status:** Wave 4B remains HELD pending Groups 3–6 (`R06–R15`) and full `#58` finding-by-finding exit audit. 19 opt-in live Neon PG tests skipped during local P2.
- **Next Row:** **R06** (Group 3: `R06–R07`, fresh author `r-sched-a` `gemini-4-neon-high` — characterize both DB schedule/attendance readers in `tests/test_schedule_ledger_store.py` before unifying decoding in R07).

### Wave 4B Recovery · Group 3 (`R06–R07`, Schedule Characterization & Unified Decoding — 4B Hold Active)
- **Range:** `3b5519c96e047933a6a4e544fbe0baab635b6eba` -> `dc81aa6a7eafddd745222e96281e24ee722d4d66`.
- **Actual Routing:** Fresh author `r-sched-a` (`gemini-4-neon-high`, retired after Group 3), fresh independent read-only verifier `r-verifier-2` (`gemini-4-neon-high`), coordinator `gemini-4-neon-xhigh`.
- **Accepted Commits & Fingerprints:**
  - `2e233ed` (**R06**): 5-source synthetic SQLite characterization suite pinning independent hand-calculated counts across `ranking_store` and `performance_store`, archive overlap sentinels, JSON-only fallback, bidirectional `(created_at, id)` tie-breaks, `AUDIT.md` #2 exception-adjusted vs raw facts, and 4-role RBAC denials (`tests/test_schedule_ledger_store.py` +1155/-0; `diff=a6037efc...`; perturbation Red proof + P1 6 passed).
  - `dc81aa6` (**R07**): lower-layer `src/schedule_ledger_store.py` (zero reverse imports) owning `GridCallOutSlot`, `decode_meta_json_payload`, `ingest_serialized_grid_slots`, `ingest_serialized_block_dict`, and safe PII-free structured warning diagnostics; deleted all 6 duplicated decoders from `src/ranking_store.py` & `src/performance_store.py` (`app +304, test +368, removed=237`, `diff=6c7c42ad...`; Red proof 3 failed + P1 34 passed).
- **Group 3 P2 Gate (`dc81aa6a7eaf`, 38 `.py` targets vs `62eecbbdfd`):** `run_checks.py --full-suite --security --format-check` **PASS** (**815 passed, 19 skipped**, `691 -> 834`, compile/import(13)/ruff/format/security/mypy PASS); `_evidence.py check` PASS; `_receipt.py check --scoped` PASS (`39 branch changes verified`).
- **Open Risks / Hold Status:** Wave 4B remains HELD pending Groups 4–6 (`R08–R15`) and full `#58` finding-by-finding exit audit. 19 opt-in live Neon PG tests skipped during local P2.
- **Next Row:** **R08** (Group 4: `R08–R09`, fresh author `r-sched-b` `gemini-4-neon-high` — share 5-source slot selection in `src/schedule_ledger_store.py` with explicit manager auth through all callers incl. `tests/test_persistence.py:1403`, `noload(driver_stat_rows)`, and safe invalid-date warnings).

### Wave 4B Recovery · Group 4 (`R08–R09`, Shared Schedule & Attendance Ledger — 4B Hold Active)
- **Range:** `fe637af80589ce1c03b55797d10e59366c076620` -> `bc931e419c6cbbda6546ad80c97e7b9f7e164496`.
- **Actual Routing:** Fresh author `r-sched-b` (`gemini-4-neon-high`, resumed cleanly after pause at `fe637af`, retired after Group 4), independent read-only verifier `r-verifier-2` (`gemini-4-neon-high`, retired after Groups 3–4), coordinator `gemini-4-neon-xhigh`.
- **Accepted Commits & Fingerprints:**
  - `5d9873b` (**R08**): `ScheduleSlotsSnapshot` + `load_schedule_slots_in_session` in `src/schedule_ledger_store.py` enforcing `require_explicit_manager` before SQL, `noload(HistoricalCycleRecordORM.driver_stat_rows)`, safe PII-free `invalid_assignment_date` warnings, and real manager `auth_context` threaded through `_load_db_attendance_summaries` and every caller incl. `tests/test_persistence.py:1403` (`app +283, test +411, removed=309`, `diff=9439edde...`; Red proof 7 failed + P1 64 passed).
  - `bc931e4` (**R09**): `parse_iso_ledger_date`, `ResolvedAttendanceEvent`, `ScheduleAttendanceLedgerSnapshot`, and `load_schedule_and_attendance_in_session` unifying call-out & tardiness resolution across `ranking_store` and `performance_store`, preserving timing metadata & consumer casing, emitting PII-free `invalid_callout_date`/`invalid_tardiness_date` diagnostics (`app +312, test +508, removed=267`, `diff=2a826ac4...`; Red proof 7 failed + P1 70 passed).
- **Group 4 P2 Gate (`bc931e419c6c`, 38 `.py` targets vs `62eecbbdfd`):** `run_checks.py --full-suite --security --format-check` **PASS** (**827 passed, 19 skipped**, `691 -> 846`, compile/import(13)/ruff/format/security/mypy PASS); `_evidence.py check` PASS; `_receipt.py check --scoped` PASS (`39 branch changes verified`).
- **Open Risks / Hold Status:** Wave 4B remains HELD pending Groups 5–6 (`R10–R15`) and full `#58` finding-by-finding exit audit. 19 opt-in live Neon PG tests skipped during local P2.
- **Next Row:** **R10** (Group 5: `R10–R12`, fresh author `r-diag` `gemini-4-neon-high` — reuse `parse_iso_ledger_date` in both unified incident paths in `src/performance_store.py` with safe PII-free diagnostics).

### Wave 4B Recovery · Group 5 (`R10–R12`, Data Diagnostics — 4B Hold Active)
- **Range:** `c726a710bbd9434a05a7a6b4ad21077199e7cf3e` -> `1ef94f020e6ad8b69001d0bf86327416540f9348`.
- **Actual Routing:** Fresh author `r-diag` (`gemini-4-neon-high`, retired after Group 5), fresh independent read-only verifier `r-verifier-3` (`gemini-4-neon-high`), coordinator `gemini-4-neon-xhigh`.
- **Accepted Commits & Fingerprints:**
  - `2c6e8d5` (**R10**): reused `src.schedule_ledger_store.parse_iso_ledger_date` in both unified incident paths (`call_out_records`, `tardiness_records`) in `list_unified_incidents_in_session` with PII-free warnings (`app +20, test +180, removed=7`, `diff=70411ca2...`; Red proof + P1 30 passed).
  - `1530103` (**R11**): safe structured `EVENT_INVALID_HUB_SUMMARY_VALIDATION` warning in `_hub_summary_orm_to_dto` for malformed persisted `validation_delta_json` / `validation_result` without inventing verified data (`app +36, test +214, removed=10`, `diff=fe245421...`; Red proof + P1 10 passed).
  - `1ef94f0` (**R12**): safe structured `EVENT_INVALID_REVIEW_SNAPSHOT_TIMESTAMP` warning in `_review_snapshot_orm_to_dto` reusing `src.attendance_time.normalize_aware_utc_datetime`, documented fallback without mutating saved DB row, and immutable-history proof (`app +25, test +258, removed=6`, `diff=c238d96e...`; Red proof + P1 9 passed).
- **Group 5 P2 Gate (`1ef94f020e6a`, 38 `.py` targets vs `62eecbbdfd`):** `run_checks.py --full-suite --security --format-check` **PASS** (**830 passed, 19 skipped**, `691 -> 849`, compile/import(13)/ruff/format/security/mypy PASS); `_evidence.py check` PASS; `_receipt.py check --scoped` PASS (`39 branch changes verified`).
- **Open Risks / Hold Status:** Wave 4B remains HELD pending final Group 6 (`R13–R15`) and full `#58` finding-by-finding Wave 4B exit audit. 19 opt-in live Neon PG tests skipped during local P2.
- **Next Row:** **R13** (Group 6: `R13–R15`, fresh author `r-vol` `gemini-4-neon-high` — skip irrelevant `swap_requests` reads for overview, trend, and ranking after proving identical outputs + 2-vs-20 driver SQL trace including worker thread).

### Wave 4B Recovery · Group 6 (`R13–R15`) & Wave 4B Exit Acceptance (HOLD LIFTED)
- **Acceptance Tip:** `0d8c2aa72334f76cf4c67212cc8fb3ada77bde01` (range from recovery start `90c6c413cf05`: `R01–R15` complete; Tasks 16–18 accepted).
- **Actual Routing:** Fresh author `r-vol` (`gemini-4-neon-high`, retired after Group 6), independent read-only verifier `r-verifier-3` (`gemini-4-neon-high`, exit verdict `#147`: **PASS — CLEARED TO LIFT 4B HOLD**), coordinator `gemini-4-neon-xhigh`.
- **Group 6 Accepted Commits & Fingerprints:**
  - `a77acad` (**R13**): `include_swap_cancellations=False` on `load_hub_overview`, `load_daily_trend_points`, `load_scorecard_ranking_inputs_in_session` with 100% equivalence proof, constant 2-vs-20 driver SQL traces incl. real worker thread, and full cancellation retention on detail/reviews (`app +23, test +652, removed=14`, `diff=5cfa0394...`; Red proof + P1 43 passed).
  - `73e055c` (**R14**): SQL pre-filtering of `swap_requests` per canonical driver (incl. `DRIVER_NAME_ALIASES`, reversed `time_off`, giveaway direction, 14-day cycle offsets, legacy fallback, 0 SQL for `archived:*`) + `EVENT_INVALID_SWAP_REQUEST_DATE` via `parse_iso_ledger_date` (`app +156, test +579, removed=24`, `diff=077551e9...`; Red proof + P1 23 passed).
  - `0d8c2aa` (**R15**): SQL `canonical_driver_key` filtering of `driver_coaching_records` & `performance_review_snapshots` before materialization, fail-closed denials before ANY SQL, and atomic attached-review rollback (`app +32, test +602, removed=23`, `diff=729c60b9...`; Red proof + P1 29 passed).
- **Board `#58` & `AUDIT.md` Finding-by-Finding Disposition (Verified at `0d8c2aa72334`, `#147`):**
  - Copied helpers (6/6): `_actor_from_ctx` -> R04 `722c9bc` (`src/auth.py:format_manager_actor`); UTC helpers -> R05 `79654fe` (`src/attendance_time.py`); decoders -> R07 `dc81aa6` (`src/schedule_ledger_store.py`); 5-source schedule & attendance aggregation -> R06–R09 `2e233ed`, `dc81aa6`, `5d9873b`, `bc931e4` (`src/schedule_ledger_store.py`; 0 reverse imports, 0 `historical_driver_stats` SQL, real `auth_context` through `tests/test_persistence.py:1403`).
  - All 9 silent parse paths: assignment/call-out/tardiness dates (R08 `5d9873b`, R09 `bc931e4`), unified incidents (R10 `2c6e8d5`), serialized `week1_start`/meta JSON (R07 `dc81aa6`), `SwapRequest` week/submitted dates (R14 `73e055c`), hub `validation_result` (R11 `1530103`), frozen review `as_of_utc` (R12 `1ef94f0`) — all emit PII-free structured warnings.
  - Remaining bugs & read volume: stale `logical_shift_key` relink & contradictory shift links (R01 `765ecda`, R02 `8a56038`), natural-key reclassification (R03 `debeea0`), swap & private history read volume (R13–R15 `a77acad`, `73e055c`, `0d8c2aa`).
- **Wave 4B Exit P2 Gate (`0d8c2aa72334`, 38 `.py` targets since `62eecbbdfd`):** `run_checks.py --full-suite --security --format-check` **PASS** (**840 passed, 19 skipped**, `691 -> 859`, compile/import(13)/ruff/format/security/mypy PASS); `_evidence.py check` PASS; `_receipt.py check --scoped` PASS (`39 branch changes verified`); independent exit suite 155/155 PASS.
- **Skips / Notes:** 19 opt-in live Neon PG tests skipped during local P2 (`RUN_NEON_INTEGRATION_TESTS=0`; verified in Wave 2 and re-required in Wave 6E/Task 43). Non-blocking SQLAlchemy 2.0 `SADeprecationWarning` on `noload(...)` noted.
- **Next Row:** **19a** (Wave 4 / Chat 4C: `19a` -> `19b`, fresh author `w4c` `gemini-4-neon-medium` — construct strict Manager-only employee print projection allowlist).

### Wave 4 · Chat 4C (`19a–19b`, Task 19 — Employee Print Allowlist & Safe Self-Contained HTML Export)
- **Range:** `e096f60a12b2cdaa9f513871c8bc842b1a3596b1` -> `3888c9c94e79e97e17165f4be697137d73765722`.
- **Actual Routing:** Fresh author `w4c` (`gemini-4-neon-medium` — prescribed Task 19 / Chat 4C model), fresh independent read-only verifier `w4c-verifier` (`gemini-4-neon-high`), coordinator `gemini-4-neon-xhigh`.
- **Accepted Commits & Fingerprints:**
  - `2c0cb7a` (**19a**): pure allowlist projection `build_employee_print_dto` + `scrub_employee_free_text` + `format_employee_speeding_provenance` in `src/scorecard_export.py` (zero `streamlit`/`sqlalchemy`) and Manager-only `build_employee_print_projection` in `src/performance_service.py` enforcing `require_explicit_manager` before SQL and reusing `load_performance_data_bundle_in_session` (`app +583, test +920, removed=1`, `diff=756899ec...`; Red proof 7 failed + P1 9 passed; pre-commit verifier counterexamples resolved multi-word/whitespace/underscore other-employee leaks, former/exception-only/canonical-key identifier collection, and colon-prefix false-positive redaction).
  - `3888c9c` (**19b**): self-contained escaped HTML5 `@media print` rendering (`EmployeePrintDocument`, `render_employee_print_html`, `render_employee_print_html_bytes`, `build_employee_print_filename`) in `src/scorecard_export.py` and single Manager-only entrypoint `export_employee_print_document` in `src/performance_service.py` delivering byte-for-byte identical UTF-8 bytes for preview & download (`app +487, test +358, removed=3`, `diff=4a0106b2...`; Red proof 6 failed + P1 15 passed; pre-commit verifier counterexamples resolved RFC `data:` URI prose false-positive and `ftp`/`ws`/`wss`/`file`/`vbscript:` scheme hardening; `HTMLParser` DOM/attribute/raw-byte scan confirmed 0 scripts/handlers/remote fetches/private canaries).
- **Chat 4C P2 Gate (`3888c9c94e79`, 40 `.py` targets since `62eecbbdfd`):** `run_checks.py --full-suite --security --format-check` **PASS** (**855 passed, 19 skipped**, `691 -> 874`, compile/import(14)/ruff/format/security/mypy PASS); `_evidence.py check` PASS; `_receipt.py check --scoped` PASS (`41 branch changes verified`).
- **Skips / Open Risks:** 19 opt-in live Neon PG tests skipped during local P2 (`RUN_NEON_INTEGRATION_TESTS=0`; re-required in Wave 6E/Task 43). Wave 4 (Tasks 13–19 + R01–R15) is now complete.
- **Next Row:** **20a** (Wave 5 / Chat 5A: Task 20 `20a–20b` via fresh author `w5a-policy` `gemini-4-neon-medium`, then Task 21 `21a–21b` & Task 22 `22a–22b` via fresh `gemini-4-neon-high` authors, with fresh read-only verifier `w5a-verifier` `gemini-4-neon-high`).
