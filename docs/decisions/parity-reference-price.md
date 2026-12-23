# Each underlying gets its own reference price, from put-call parity

- **Status:** accepted
- **Date:** 2026-08-31; VIX 2026-09-01
- **Code:** `ingest/jobs/__init__.py` (`forward_from_parity`, `reference_price`,
  `compute_watchlist`), `ingest/jobs/snapshot_sweep.py`

## Decision

- The strike band of the watchlist uses the reference price of that underlying.
- For SPX and VIX the price comes from put-call parity on our own chain.
- The VIX result is the VX future. That is correct, so do not change it into a
  spot VIX.
- Without a rate curve the sweep uses `r = 0` and stores `method="parity-r0"`.
- The watchlist filters by liquidity as well as by strike.

## Why

**One band for all was a silent failure.** The first version used the SPY price
for every contract. SPX trades near ten times SPY, so on 2026-08-31 it chose 2
of 28,648 SPX contracts, and the run looked healthy.

**The index level is not for sale on this plan.** `I:SPX` returns 403 on every
endpoint. Parity needs only the chain that we already have: for each expiry,
take the strike where call and put are closest, then `F = K + e^{rT}(C - P)`.

**VIX options are options on the VIX future of the same expiry,** so the parity
forward is that future. A term structure model needs exactly that.

**The sweep must not fail because the rates are late,** so it uses `r = 0` and
says so in the row.

**A liquidity filter is better than a narrower band.** It keeps every contract
that trades and drops strikes that do not.

## Evidence

- 2026-08-31: SPX expiries gave 7684 to 7698. SPY x 10 gave 7673.8, about 0.2%
  low, which fits the dividends.
- 2026-09-01: the VIX curve was 15.26 / 16.28 / 16.58 / 17.23 / 18.16 / 18.47.

## What would change it

A plan that includes the index levels. Parity would still be the check.
