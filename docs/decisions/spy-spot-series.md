# One SPY price for every session: the close, or the parity price

- **Status:** open: the noise must be measured again
- **Date:** 2026-09-06
- **Code:** `signals/spot.py`, `signals/har_rv.py`, `scripts/build_spy_spot.py`

## Decision

- Use the day's close when we have the bar. Otherwise use the forward of the
  shortest SPY expiry: `S = F e^(-rT) + PV(dividends)`.
- Store the source in `src`. When both exist, store the difference in `resid`.
- Treat the series as a real price, with no Roll correction for noise, as long as
  the noise is below 25% of the median daily move.

## Why

**Realized vol needs a price on every session.** The day bars cover only about
two years. The term structure goes back to 2022-08-31.

**The shortest expiry** almost never has a dividend before it, so there is
nothing to estimate. The rest is a cash identity, with money time for the
discount and never the row's session count.

**The noise test counts only real daily moves.** Two bars count as one move only
when their sessions are next to each other. A move over several days counted as
one makes the daily move look larger, and then the noise looks smaller. Longer
moves are dropped and not scaled, because scaling assumes the random walk that
the test should measure.

**Dividends are a full list in every partition.** The daily job uses the list of
that day. The archive script uses the newest one, because older sessions have no
list of their own.

## Evidence

Measured on 2026-09-06 over 1007 sessions, 169 of them with both prices: median
difference $0.35, p90 $1.01, largest $5.91, lag-1 autocorrelation -0.09. That is
11% of the median daily move.

**This number is out of date.** On 2026-12-10 the test was corrected, because it
had counted moves over several days as one. That error pushed the result toward
"no correction".

**The daily list can miss tomorrow's dividend.** The vendor added the dividend of
2026-09-18 to the list only on that day. So the difference stored for 2026-09-17
is -1.93, about one dividend, and 2026-12-17 shows the same. The stored price is
right, because the close was used.

## What would change it

Run `scripts/build_spy_spot.py --calibrate-only`. Above 25%, realized vol from the
parity part of the series needs a Roll correction.
