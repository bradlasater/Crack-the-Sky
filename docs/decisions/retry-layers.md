# Three layers of retry, each for a different kind of failure

- **Status:** accepted
- **Date:** 2026-09-19; the wider restarts 2026-11-04
- **Code:** `ingest/common/http_client.py`, `ingest/common/cli.py`,
  `deploy/schedule.json`

## Decision

| Layer | Handles | Waits |
|---|---|---|
| HTTP client | one request: 429, 5xx, network | 1 s, then double |
| `run_job` | the whole run, for short failures only | about 30 s |
| systemd restart | a new run | set for each unit in `schedule.json` |

- `_is_retryable` decides by exception type. Errors that will not go away (403,
  other 4xx, a wrong schema, a wrong argument) fail at once.
- `FlatfilePullError` (a late vendor file) is not retried inside the run.
- `flatfile_pull` may start 8 times, 30 minutes apart, so it tries until about
  15:30. The jobs that read its files (`term_structure`, `surface`,
  `coverage_audit`) may start 9 times, so their last try comes later.
  `tests/test_schedule.py` checks that order.

## Why

**A restart is a new run.** The failed run has already sent `/fail`, so a short
network problem would page if only systemd retried. Some units have no restart
at all. Retries inside the run share one `/start` and send one final ping.

**Waiting 30 seconds does not help when a file is hours late.** It would only
make the run three times longer before systemd gets its turn.

**An S3 error in the repair sweep is raised as it is.** `run_job` then retries
the run. Yesterday's data has already landed, so only the sweep repeats.

**A job that reads another job's files must keep trying longer than that job.**
On 2026-11-04 two files for the day before came out after 12:00.
`flatfile_pull` landed them on its 12:30 try, but the three readers had already
used their three tries by about 12:36. That day had no `vol_surface` and no
`atm_term_structure` until a person rebuilt them.

**The restart window must be longer than all the tries together.** In
`schedule.json`, `interval_sec` must be more than `burst` x `sec`. If not, the
limit is never reached, and the unit restarts forever without an alert.
`restart: null` is for units that run again within seconds anyway.

## What would change it

A scheduler that knows which job depends on which.
