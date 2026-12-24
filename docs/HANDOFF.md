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
