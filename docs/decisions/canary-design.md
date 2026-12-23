# The daily canary tests our own maths, not the vendor's numbers

- **Status:** accepted; the stored pair check only reports
- **Date:** 2026-09; pair check 2026-12-10
- **Code:** `pricing/drift_check.py`

## Decision

- Pass or fail depends on identities of our own numbers, near the money
  (`|K/F - 1| <= 5%`):
  - the stored price gives the market price back;
  - put-call parity holds on closing prices;
  - gamma and vega of a call and its put are equal at one shared vol.
- The run fails when the median error is too large, or when too many contracts
  fail. One bad print cannot fail it.
- Vendor greeks are compared for information. They can fail the run only when
  enough contracts have them. Missing vendor vols are not a failure.
- The surface check uses the landed parameters of the *previous* session.
- The check of the stored call and put greeks only reports
  (`PAIR_GREEKS_GATE = False`).

## Why

**A vendor number is not the truth,** and it can be missing. A broken engine
breaks the identities.

**What each check can see:**

- *Repricing* uses the same engine as the inversion, so the error is only the
  solver's. It does not test the market data.
- *Parity* is skipped when a leg uses a last trade, because the two trades can be
  from different moments.
- *The shared vol check* sees only different inputs (S, T, r, q). It cannot see a
  pricing error, because the values are equal by construction.
- *The stored greeks* use each leg's own vol. A gap means that the two prices
  disagree, or that the engine treats calls and puts differently. This is
  stricter than the rest, so it reports first. The limit for gamma must be tuned:
  at SPX levels gamma is about 1e-3, below today's limit, so it cannot fire.

**The previous session's surface.** The build for a session runs the next day at
12:15, so at 17:00 today's does not exist. A missing partition is skipped. One
that exists but is empty, broken or for another date is a failure.

**Every end must be logged.** On 2026-09-01 the run logged `job_start` and then
nothing. This job does not use `run_job`, so it catches everything, reports it
and raises it again. The settings are checked inside that guard too, so a wrong
setting does not look like a run that was never started.

**No default rate.** Without a curve, every row is skipped and the run fails. See
[the Treasury curve](treasury-curve-no-default-rate.md).

**The run time is bounded:** at most 400 tree rows, and SPY only within 5% of the
forward.

## What would change it

After a week of clean reports, set `PAIR_GREEKS_GATE = True`.
