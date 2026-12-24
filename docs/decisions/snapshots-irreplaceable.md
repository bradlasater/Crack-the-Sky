# Option snapshots come first, because they cannot be pulled again

- **Status:** accepted
- **Date:** 2026-08-31, partial failures 2026-09
- **Code:** `ingest/jobs/snapshot_sweep.py`, `ingest/common/ratelimit.py`

## Decision

- The sweep runs every minute, and every other REST job gives way to it.
- The chains (SPY, SPX, VIX) are swept at the same time and fail one by one. A
  failed chain is recorded and the others still land. The run fails only when
  every chain fails.
- A second Healthchecks check, `snapshot_sweep_all_chains`, is pinged only when
  every chain came back clean.
- Raw JSONL is off by default. `--raw` turns it on.

## Why

Trades and bars can be pulled from the S3 flat files years later. Implied vol,
greeks, open interest and the underlying price exist only at the moment of the
sweep.

**Chains in parallel.** SPY takes about 55 pages (7 s), SPX about 115 pages
(13 s) and VIX about 7 pages (1 s). In parallel the run takes as long as the
slowest chain, and that fits in one minute. Pages inside one chain stay in
order, because each page names the next.

**One bad chain must not fail the run.** Each chain writes its own file. If one
error left the job, `run_job` would retry the whole sweep and write a second
file for the chains that had already landed. Doubled snapshot rows cannot be
repaired from another source.

**When every chain fails, the first chain's own exception is raised again.**
`cli._is_retryable` looks at the exception type and not at its cause. A
`RuntimeError` around a 429 would get one attempt and not three. A retry is safe
here, because nothing landed.

**The second check alerts by silence.** A run with one failed chain still
reports success, so the job's own check stays green even if that chain is down
all day. Pinging `/fail` for each bad chain would page on every short 429. The
second check pages only when a chain stays down longer than its grace time. A
dry run does not ping it, because it lands nothing.

**No raw copy.** Raw is about 6 GB a day, and every field the schema uses is
already in the parquet.

## What would change it

A vendor plan that sells historical chains with greeks and open interest.
