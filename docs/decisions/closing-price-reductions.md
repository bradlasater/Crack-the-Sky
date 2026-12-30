# Build the term structure and the surface from the last hour of trades

- **Status:** accepted
- **Date:** 2026-09; closing prices from one hour 2026-12-23
- **Code:** `pricing/closing_marks.py`, `pricing/term_structure.py`,
  `pricing/surface.py`

## Decision

- The source is `option_minute_bars`, and only the rows from the flat file.
- A price is a contract's last trade in the 60 minutes before the close. The
  close is 16:00 ET, or 13:00 on a half day. A contract with no trade in that
  hour has no price, and the day close is never used instead.
- Strike and expiry are read from the ticker.
- The forward comes from `forward_from_parity`, and pricing uses Black-76. For
  SPY, SPX and SPXW, an expiry with fewer than 3 call/put pairs takes its forward
  from the expiries on both sides. VIX and VIXW never do.
- "At the money" is the strike nearest the forward that has both a call and a
  put. Both vols are stored, not only the average.
- A price that gives no vol becomes null, never zero.
- A second run replaces the first one.

## Why

**Flat files have a history.** They go back to 2022-08-31. Snapshots start on the
day the sweep started.

**All prices must come from the same time.** Until 2026-12-23 the source was
`option_day_bars`. A day close is the last trade of the day, and that trade can
be hours old. SPXW also trades after 16:00. A smile fitted to such prices mixes
several moments of the day.

**One function for the forward.** The term structure, the surface and the canary
must agree on F for the same day.

**No spot and no dividend yield.** This plan has neither for the index, and with
the forward they are not needed.

**Neighbours can fill a forward only on a smooth curve.** SPY, SPX and SPXW have
one. Each VIX forward is its own VX future.

**What the two legs show.** If the strike is also the one that parity chose, the
two vols are equal by construction, and that proves nothing. Often the strikes
differ, and then the gap says something.

**Both legs must exist.** The nearest strike often has a trade on one side only,
and an average of one leg is not what the column promises.

**Null, not zero.** An old at-the-money price can sit on the lower bound, and the
solver returns 0.0. The market never says "no volatility". A zero would pull every
average down.

**The curve is read once for each session,** because a chain has about 100
expiries.

**The day count is bound to the data root of the run,** so a rebuild in a staging
folder cannot use the live calendar.

## Evidence

- On 40 sampled sessions, the median strike in the 5 to 45 day book last traded
  36 minutes before the close. One in ten was more than five hours old.
- Known forwards were hidden and filled in again on 121 sessions. The median error
  was 2 to 6 bp for SPY, SPX and SPXW, and 75 to 180 bp for VIX and VIXW.

The full study is in [the surface coverage plan](../plans/surface-coverage.md).

## What would change it

Quotes, or enough years of snapshots to fit on.
