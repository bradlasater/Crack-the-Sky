# Invert each price with the engine that prices it again

- **Status:** accepted
- **Date:** 2026-09-05 (issue #43)
- **Code:** `pricing/iv.py`, `pricing/from_market.py`, `pricing/drift_check.py`

## Decision

- SPY is American and uses the CRR tree. SPX, SPXW, VIX and VIXW are European and
  use closed-form BSM.
- The solver follows the engine of the row, not the style of the contract.
- The American solver uses the same number of steps as the engine (51 for the
  chain) and only Brent's method.
- `--euro-iv` forces the European solver everywhere, for a comparison.

## Why

**The two are not always the same.** An SPY strike far from the money is priced
with BSM to save time, and so are the rows after the limit of tree rows. If the
tree inverted such a row, the early exercise premium would appear as an error in
the repricing check.

**The same tree.** The vol is the number that gives the price back on that tree.
A tree with more steps gives a slightly different price.

**No Newton for the tree.** Newton needs vega. The tree has no formula for it, and
two more trees for each step cost more than Brent's search.

**The search starts above zero.** Below `|r - q| √dt` the tree is no longer free
of arbitrage, and the engine raises.

**Zero means "no information".** A deep in-the-money American put is best used at
once, so its price is `K - S` for every vol. The solver returns 0.0, as the
European one does at the bound. Callers treat it as no answer, not as zero vol.

**More precision in the solver does not help.** The tree's own error is larger
than about 1e-6 in vol.

## Evidence

2026-09-01 to 09-04, 51 steps, repricing error: European median about 3e-13 and
at most 2e-10; American p90 about 2e-6 and at most 1e-5. The canary's limits
depend on the 51 steps.

## What would change it

A faster American engine, so that every SPY row can use it.
