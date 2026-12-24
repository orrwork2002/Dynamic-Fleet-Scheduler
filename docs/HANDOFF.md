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
