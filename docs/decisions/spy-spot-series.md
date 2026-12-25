# One SPY price for every session: the close, or the parity price

- **Status:** accepted
- **Date:** 2026-09-06; measured again 2026-12-23
- **Code:** `signals/spot.py`, `signals/har_rv.py`, `scripts/build_spy_spot.py`

## Decision

- Use the day's close when we have the bar. Otherwise use the forward of the
  shortest SPY expiry: `S = F e^(-rT) + PV(dividends)`.
- A close can be written by hand in `PUBLISHED_CLOSES` for a session that has
  neither. Check it against two public sources.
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

Measured on 2026-12-23 over 1082 sessions, 578 of them with both prices: median
difference $0.10, p90 $0.30, largest $5.63, lag-1 autocorrelation -0.22. That is
3% of the median daily move, far below 25%.

The first result, on 2026-09-06, was $0.35 and 11%. It used day closes for the
options, and it counted moves over several days as one. Both are corrected.

**One close was written by hand.** On 2024-08-05 the vendor's option file stops at
13:15, and the SPY bars start a month later. Without that row, `rv_forecast` loses
the session and the 22 after it.

**The daily list can miss tomorrow's dividend.** The vendor added the dividend of
2026-09-18 to the list only on that day. So the difference stored for 2026-09-17
is -1.93, about one dividend, and 2026-12-17 shows the same. The stored price is
right, because the close was used.

## What would change it

Run `scripts/build_spy_spot.py --force` when the day bars reach further back. It
builds the stored rows again and then measures the noise. `--calibrate-only` is not
enough, because it only reads the rows that are there. Above 25%, realized vol from
the parity part of the series needs a Roll correction.
