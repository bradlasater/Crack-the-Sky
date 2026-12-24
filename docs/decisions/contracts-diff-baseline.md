# Compare each underlying's contracts with its own last list

- **Status:** accepted
- **Date:** 2026-09-02; the expired pass 2026-09-05
- **Code:** `ingest/jobs/contracts_sync.py`

## Decision

- "New" and "gone" are counted against the newest partition that holds the same
  underlying.
- `--expired` adds `--force` by itself. That force opens the gate only for the
  expired pass.

## Why

**The underlyings share a partition and are synced one after another.** At 08:00
SPY writes today's partition first. SPX then compared itself with a partition
that had no SPX in it. On 2026-09-02 this reported 28,642 new SPX contracts and
none gone. "Gone" was always zero, so a large delisting would never have shown.

**File names answer first.** A clean file is named after its underlying. So a
partition without such a file is skipped, and the job does not read the whole
history on the first run for a new underlying.

**The expired pass runs on Saturday, which is never a trading day.** The market
gate stopped it before any work, and a stop at the gate counts as a success. The
check was green while `contracts_expired` did not exist. On 2026-09-05 the job
started at 09:00:01 and ended one second later.

**The normal pass checks the calendar again.** The added force would otherwise
write a `contracts` partition for a Saturday. Only a `--force` that a person
typed opens that pass. The weekday runs must not write on Thanksgiving either.

## What would change it

One partition for each underlying, or a separate job for expired contracts.
