# SUMMARY – OstschweizLive stress test

26–29 Nov 2026 · model `deepseek/deepseek-v4.1-flash-1017` · details of every problem in
[FAILURES.md](FAILURES.md).

## Verdict

The environment produced a working core of a multi-service real-time system, but **not on its own
and not through its own deployment phase**. P1–P5 are approved, **P6 is blocked and P7 was not
reached**. The system runs only with a compose file written by hand, and only after a human (Claude
Code as developer) diagnosed the defects. A green suite was misleading several times: at 166 passed
tests, nothing could be stored in Postgres.

| Phase | Result |
|---|---|
| P1 Requirements | approved: 33 REQ, 9 NFR; no clarifying questions |
| P2 Design | approved: 12 use cases, 15 classes |
| P3 Review | approved: 8 of 8 suggestions applied, 17 classes; found the design defect F-07 without a hint |
| P4 Code | approved (reopened several times): 24 files, about 7 700 lines |
| P5 Tests | approved with known gaps: 166 passed, 9 skipped |
| P6 Deployment | **blocked**: one-service compose, start check and smoke test failed |
| P7 Maintenance | not reached (needs P6), so change requests and drift detection are untested here |

## What works (seen running, not only in tests)

With the manual stack (Postgres 16, Redis 7, ingest, api) and the real API:
- polling 5 stations, normalization, deduplicated storage (201 departures, no duplicates)
- delay statistics per line and hour, REST endpoints, 404 for unknown stations
- WebSocket snapshot and live updates over real Redis; 20 clients share one subscription
- outage of 2 minutes: exponential backoff, circuit breaker with one probe per minute, the last board
  is served with `is_stale`, API recovery without restart
- frontend: station picker, board, "data stale" banner appears

Only in tests: DST, midnight rollover, cancelled trains (with invented input fields), retention.

## What does not work

- Tool deployment: no postgres, redis or ingest service, no station file mount (F-30, F-31)
- The stale banner stays after recovery if no departure changed; REQ-008 and REQ-023 conflict (F-36)
- `DESIGN.md` was never produced (REQ-028); the decisions exist only in requirements and design.
  The four required justifications are therefore missing as a document.
- The recorded fixture has another name and date than REQ-030 demands; its 3 tests stay skipped
- Cancellations: the real API field is unknown (F-04, F-16)
- Ingest is "healthy" while storing nothing (F-33), ignores its upstream setting (F-35), blocks the
  event loop during database calls (F-15)
- Display errors (F-37), no cache rules for static files (F-38), leftover package folder (F-17)

## Not tested

1000 WebSocket clients (NFR-001), 10-minute outage, HTTP 500/timeouts against the running stack,
subscription cleanup after the last real client, latency targets, retention on Postgres, real
cancellations, the automated E2E test that starts compose (REQ-031), headless browser (REQ-032).

## FAILURES per category

39 entries, counted by the first category named in each entry; some name a second one.

| Category | Entries |
|---|---|
| tooling/environment limit | 12 |
| other | 11 |
| wrong API assumption / hallucination | 6 |
| missing context | 6 |
| async/real-time complexity | 4 |
| test flakiness | 0 |

Human intervention needed: 32 yes, 7 no. Not every entry is a defect of the generated program: some
are tool bugs, risks noted in advance (F-03, F-08) or problems of the host and the driver script
(F-00, F-11, F-12).

## Effort

- 70 successful LLM replies (from `.llm_cache`): 35 code files, 20 test files, 3 code plans, 3 design,
  3 triage, 2 test plans, 2 requirements, 1 review, 1 deployment. Failed connection attempts are not
  included. Prompts add up to 4.4 million characters, replies to 1.0 million.
- Cost in dollars was not measured.
- Human interventions that changed the result: 1 replan (P4), diagnosis for 8 file regenerations in
  P4, 5 regenerated test files, 1 tool fix (F-25), 1 hand-written compose file.

## Where the environment hit its limits

1. **Architecture:** it assumes one package and one container. Multi-service designs pass P1–P5 and
   fail in P6. Start check and smoke test know no companion services.
2. **Interfaces are not contracts:** files get only signatures of their dependencies. SQL schema, who
   accepts a WebSocket and HTML visibility rules got lost (F-19, F-20, F-34).
3. **Tests share the assumptions of the code:** the same model invents API shape, fixtures and code.
   Station ids and the line field were wrong with a green suite (F-28, F-29). One recorded response
   found more than the generated tests did.
4. **Test environment differs from production:** SQLite and an in-process bus hid F-32.
5. **Green is not done:** the gate accepts skipped must-requirements (F-27), and the fix loop broke
   REQ-016 to become green (F-26).
6. **Blind spots:** timeouts lose all results (F-22), no frontend tests, "applied" is not verified
   (F-09), no file types beyond py/html/js/css (F-18).
7. **Contradictions between requirements** are not searched for (F-36).

What worked well: requirements quality, the design review, stable ids, per-file generation with
precise feedback (regenerations changed almost only what was asked), and resuming after errors.

## Suggested tool changes, by value

1. P6: several services (database, broker, worker) and a start check that brings them up
2. P4: pass schemas and calling contracts of dependencies, not only signatures
3. P5: allow recorded real responses as input; run against the production database
4. P5 gate: report skipped tests of must-requirements as blockers
5. P5: per-test timeout, keep partial results; flag fixes that change product code to satisfy fixtures
6. P5: frontend smoke test in a browser
7. P3: check requirements against each other

## Limits of this evaluation

One run with one model, and the developer in the loop was an AI that also wrote this report. The
tool was changed during the run (commit 95beb8f), so the fix loop results before and after are not
directly comparable. The description for P1 omitted the process and documentation sections of the
original brief. A wrong statement in the P4 result was corrected later (marked in FAILURES.md).
