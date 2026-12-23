# One rate limit for the whole box, with priority for the sweep

- **Status:** accepted
- **Date:** 2026-08-31; rate raised 2026-09-03
- **Code:** `ingest/common/ratelimit.py`, `ingest/common/http_client.py`

## Decision

- All processes draw from one token bucket, kept in `_meta/ratelimit.json`.
- 60 requests a second, with a burst of 40.
- Jobs whose data can be pulled again use `priority=LOW`. They stop at a reserve
  of 35% of the burst, and they wait while a normal caller is waiting.
- If the state file cannot be used, a private bucket takes over and the job runs.

## Why

**One bucket for the box.** The vendor counts requests per account, not per
process. Separate limits of 40 for each job added up to 80 or more. The data
that would suffer is `option_snapshots`, which cannot be pulled again.

**Rate and burst come from different tests.** On 2026-09-03, after the close, 40,
60, 80 and 100 requests a second all gave no 429 and the same latency (p50 79 to
86 ms). 60 uses part of that room, because the test ran when the vendor was
quiet. The 429s on 2026-08-31 came from tight bursts, which this test did not
cover, so the burst stays at 40.

**A reserve alone is not enough.** It covers only the first moment. A sweep needs
about 173 requests, and the reserve holds about 14. After that, a busy
low-priority job would win its share of every new token. So a waiting sweep also
puts a claim in the state file, and low-priority jobs stop while it is there.
The claim lasts one second and is renewed, so a job that dies cannot block the
others for long.

**Losing the state file must not stop a sweep.** The limit is good manners, not
correctness.

## Evidence

2026-08-31: 60 requests one after another took 12.9 seconds with no 429. The
vendor sends no `X-RateLimit-*` headers.

## What would change it

429s in the logs at the current rate, or a published limit from the vendor.
