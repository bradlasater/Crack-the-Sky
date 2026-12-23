# Every price is a trade, so old trades are dropped

- **Status:** accepted
- **Date:** 2026-09-04 (issue #44)
- **Code:** `pricing/from_market.py`, `marketdata/types.py`

## Decision

- The price is the last trade, or the day's close when there is no last trade.
- A last trade older than 60 minutes at the as-of time is skipped and counted as
  `n_stale`. The day's close does not replace it.
- One time is used for the whole chain: the newest file stamp.
- SPX has no spot price here, so the parity forward is used with Black-76.

## Why

**There are no quotes on this plan.** Bid and ask return 403, both on the API and
as a flat file. So nothing in the data shows a spread.

**What that means for every implied vol:**

- A trade can be at the bid, at the ask or between them. The vol is off by an
  unknown amount, at worst about half the spread. The effect is largest in the
  far strikes, which make the skew. It does not average out over time.
- We cannot drop wide markets, because we cannot see them. Volume and open
  interest are the only filters.
- A last trade can be very old. On 2026-09-01 to 09-04, at 16:40, the median last
  trade of a traded SPY contract was 7 to 25 hours old. With today's spot, that
  gives a vol that never existed.

**Why 60 minutes.** Options stop at 16:15, so at 16:40 the newest trade is already
25 minutes old. Less than about 30 minutes would drop everything. Of the put
prices below intrinsic value in that sample, 74 to 100% were older than 60 minutes.

**No fallback to the close.** The check that reprices the option needs a price
from the same moment, and an old close is not one.

**Why one time for the chain.** SPX rows have no underlying time stamp, so their
own stamp becomes the trade time. T would then start at the trade, and every
trade would look zero minutes old. The sweep writes the forwards file a few
milliseconds after the snapshot, so the newest stamp of both files is used.

**A contract that never traded has no stamp at all.** On 2026-09-01 that was 421
of 1,520 VIX rows. They are counted and skipped, not an error.

## What would change it

A plan with bid and ask quotes. Then use the mid price and filter on the spread.
