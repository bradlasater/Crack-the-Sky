# Discount with the Treasury curve, and fail when there is none

- **Status:** accepted
- **Date:** 2026-08-31; Monday to Friday schedule 2026-09-21;
  curve of the day 2026-12-23
- **Code:** `ingest/common/rates.py`, `ingest/jobs/rates_sync.py`,
  `pricing/from_market.py`, `pricing/term_structure.py`, `pricing/surface.py`,
  `deploy/schedule.json`

## Decision

- The rate for an option is the par curve at or before the date, read in a
  straight line between the quoted tenors and flat outside them.
- There is no default rate. No curve means an error.
- A caller may pass its own `r`, and then that value is used.
- `rates_sync` runs Monday to Friday, before the jobs that price.
- Jobs that build history use `load_session_curve`: the newest curve that had
  landed by the day after the session.

## Why

**A fixed 4% was wrong in one direction.** On 2026-08-28 the short end of the
curve was 3.84% (1 month) to 3.90% (3 months). For a book of 5 to 45 days, 4.00%
puts a small error of the same sign into every implied vol.

**A wrong rate cannot be seen in the output,** so a silent default is the worst
answer. The live snapshot sweep is the one exception: it stores a row marked
`parity-r0`, because its data cannot be collected again.

**A straight line is simple on purpose.** It cannot invent a curve shape that is
not in the data. Better curves belong in a model, not in a lookup.

**Every partition is read.** `dt=` is the day we fetched the data, not the day of
the curve. A `--full` run writes old history into new partitions, so the newest
partition can hold rows from 1962. Stopping at the first match could price today
with a curve that is decades old.

**A rebuild must not see the future.** The Treasury publishes about two days late.
The daily job for a session sees the curve of an earlier day, but a rebuild months
later would find the session's own curve. Then a backtest would use a rate that
nobody had. History that was loaded in one go has no true landing date, so it gets
an estimate: two curve dates after its own, which is when live curves land.

**The result is kept in memory.** One chain asks for the same curve hundreds of
times. Before this, a full rebuild took 63 minutes; after it, a few. A program
that writes a curve and reads it again must call `clear_curve_cache()`.

**Why not Tuesday to Saturday, like the jobs around it?** This job does not work
on "yesterday". It fetches the latest curve. A Saturday run only hit the market
gate and landed nothing (2026-09-19), and without a Monday run everything that
day was priced from a curve three trading days old.

**The history walk can stop and go on.** The Fed endpoints allow about 5 requests
and then return 429 for about 30 seconds, so `--full` uses 0.2 requests a second.
Being stopped by the limit is normal. The job saves its place and exits 0. Any
other error fails the run.

**When two rows have the same date, the first landed one wins.** A later
correction by the source is therefore not used. This is in the backlog.

## What would change it

A book with long expiries, where par yields are too rough and zero rates matter.
