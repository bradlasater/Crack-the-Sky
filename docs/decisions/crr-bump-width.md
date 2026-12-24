# Bump spot and strike by one step of the tree

- **Status:** accepted
- **Date:** 2026-12-10
- **Code:** `pricing/engine.py` (`_bump_greeks`)

## Decision

- Spot and strike bumps are as wide as the distance between two bends of the
  tree price: `2σ√(T/n)` in log terms.
- That width is worked out again for each tree with a different σ or T, always
  from the first S or K.
- Delta and gamma use five points; dual gamma uses three.
- The σ, r, q and time bumps stay small.
- Trees are cached by their exact arguments.

## Why

**The tree price is a line with bends.** With a fixed number of steps it bends
only where an end node crosses the strike. The old bump, `1e-4 x S`, was about 70
times smaller than the distance between bends. It measured one straight piece:
gamma was about 0, and speed, zomma, color, vanna and charm were noise. A bump of
one bend gives every position the same weight.

**A fixed width is not enough.** A tree with another σ or T has another grid. With
one width for all, vanna, zomma, charm and color would measure the difference
between the grids.

**Five points, because the step is wide.** With three points the error is visible
at the money on the 51-step tree. The extra points are the ones that gamma prices
anyway.

**Small bumps for the rest.** The price is smooth in them between the rare bends.
Volga, ultima and veta carry the tree's own error, and a wider bump only replaces
it with another one.

**The cache changes nothing.** `crr_price` depends only on its numbers, and each
point is written as `S + k x h` in one expression, because `(S + h) + h` is not
always `S + 2h` in floating point. One call prices 36 trees.

## Known limits

- With fewer than about 200 steps, zomma and color far from the money can be
  wrong by several times.
- Dual gamma reads about 1.5 to 3% low at 51 steps. It is used only with
  `gamma_kind="dual"`.

## Evidence

`tests/pricing/test_bump_greeks_characterization.py` compares the cached and the
plain path in one process, bit for bit. Its fixed numbers use a tolerance of
1e-8, because `exp` and `pow` differ slightly between machines. The widths were
measured against BSM on calls with `q = 0`.

## What would change it

A tree with a smooth price (Leisen-Reimer), or automatic differentiation.
