# Match the whole OPRA root, and read every year as 20xx

- **Status:** accepted
- **Date:** 2026-08-31; one decoder 2026-09; other roots in our chains 2026-11-09
- **Code:** `marketdata/opra.py`, `ingest/jobs/__init__.py`,
  `scripts/purge_foreign_roots.py`

## Decision

- We keep five roots: SPY, SPX, SPXW, VIX, VIXW.
- A ticker is matched on the whole root, up to the six digits of the expiry.
- Check the root of the ticker, not only the underlying that the vendor gives.
- The two-digit year always means `2000 + yy`.

## Why

**The start of a name is not enough.** `O:SPX…` also matches SPXL, a 3x ETF, and
`O:VIX…` matches VIXY, another ETF. The six digits show where the root ends.
SPXW carries about 98% of all SPX option trades, so it must be in.

**The vendor files other roots under our underlyings.** Since 2026-11-09 the SPX
chain contains SPXO, and the SPY chain contains B1SPY. They mixed a second
series into the same strikes and so into the parity forwards. Raw files keep the
full answer. `purge_foreign_roots.py` cleaned the partitions that were landed
before the fix.

**No 19xx.** Everything we read is from 2020 or later. A year of 80 or more means
a broken ticker. As 2080 it is clearly wrong; as 1980 it would be an option that
expired long ago. Two decoders once disagreed here, so now there is one.

## What would change it

A new product. Add the root, its style and its settlement time in
`marketdata/opra.py`, and check the vendor's chain for other roots.
