# Build the term structure from day bars, with the forward from parity

- **Status:** accepted
- **Date:** 2026-09
- **Code:** `pricing/term_structure.py`, `pricing/surface.py`

## Decision

- The source is `option_day_bars`, not `option_snapshots`.
- Strike and expiry are read from the ticker.
- The forward comes from `forward_from_parity`, and pricing uses Black-76.
- "At the money" is the strike nearest the forward that has both a call and a
  put. Both vols are stored, not only the average.
- A price that gives no vol becomes null, never zero.
- A second run replaces the first one.

## Why

**Day bars have a history.** They go back to 2022-08-31. Snapshots start on the
day the sweep started.

**One function for the forward.** The term structure, the surface and the canary
must agree on F for the same day.

**No spot and no dividend yield.** This plan has neither for the index, and with
the forward they are not needed.

**What the two legs show.** If the strike is also the one that parity chose, the
two vols are equal by construction, and that proves nothing. Often the strikes
differ, and then the gap says something.

**Both legs must exist.** Day bars hold only contracts that traded. The nearest
strike often has one side only, and an average of one leg is not what the column
promises.

**Null, not zero.** An old at-the-money price can sit on the lower bound, and the
solver returns 0.0. The market never says "no volatility". A zero would pull every
average down.

**The curve is read once for each session.** A chain has about 100 expiries. When
this was added, a full rebuild went from about 63 minutes to a few. The curve
reader now has its own cache as well.

**The day count is bound to the data root of the run,** so a rebuild in a staging
folder cannot use the live calendar.

## What would change it

Quotes, or enough years of snapshots to fit on.
