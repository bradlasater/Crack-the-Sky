# Fit one SVI smile per expiry, and never store one with arbitrage

- **Status:** accepted
- **Date:** 2026-09-06; bounded center 2026-09-29; checks near the data and dropped
  slices 2026-12-23
- **Code:** `pricing/surface.py`, `scripts/build_surface.py`

## Decision

- Fit raw SVI, `w(k) = a + b(rho(k-m) + sqrt((k-m)^2 + sigma^2))`, to the total
  variance of the out-of-the-money options. SPX and SPXW only.
- Drop prices at or below 3e-5 of the forward before the fit.
- The start values come from the data, and `m` stays inside the quoted strikes.
- **Butterfly rule:** `g(k) >= 0`, checked up to three of the slice's own standard
  deviations past its strikes, and never more than 1.0 in `k`.
- **Calendar rule:** total variance must not fall below any earlier expiry, compared
  only where both have strikes.
- A fit that breaks a rule is done again with both rules as hard limits. The new
  fit is kept only when its error stays below half of the mean total variance.
- A slice that still fails is dropped and logged. The others land. Each root is fit
  on its own.

## Why

**SPX and SPXW only.** SPY options are American, and this fit uses the European
solver. VIX options are on the VX future, which is another modelling question.

**Out of the money only.** Those options trade most, and their price is nearly all
time value. In a price near zero, the tick size decides the vol, not the market.

**Fit the minimum `w0` and not `a`.** Then "variance is never negative" is a simple
limit on one parameter, and the solver cannot step over it.

**The center stays inside the strikes.** Outside them no price fixes it. A free
center gave a fit that looked good at the strikes but had a wing with negative
density (SPXW, 2026-09-28). The next expiry then could not clear that wing.

**The rules stop near the data.** No-arbitrage is a statement about prices. Far past
the strikes there are none, and the old checks there rejected good smiles. So the
surface promises nothing further out.

**Every pair of expiries is compared, not only neighbours.** An expiry in the middle
says nothing about strikes that it does not have.

**One set of points for the limit and the check.** Both use multiples of 0.0025 in
`k`. With two different sets, the check found tiny crossings between the points that
the fit had never seen.

**The check also looks between the points.** A band of negative density can be 0.001
wide, so no fixed step is safe. The check searches around each local minimum. When
a repaired fit has such a dip, its place is added to the limits and the fit goes on.

**The repair starts from an allowed point.** If SLSQP starts outside the limits, it
slides to a flat line. A flat slice has `g = 1` everywhere, so there is always an
allowed point on the way from the start value to it.

**The repair must still explain the prices.** Past half of the mean variance the
arbitrage is in the data, and a repaired smile would be invented.

**Drop the slice, not the session.** One bad long expiry used to remove the whole
day. The audit warns about a dropped SPXW expiry of 45 days or less.

**No refit when reading.** `load_surface` reads the stored numbers and checks the
calendar rule again.

## Evidence

- Before these rules, 347 of 1,020 sessions had no surface. In 184 of them SPXW fit
  well and was lost because SPX failed.
- 97% of the calendar failures were at `|k| > 0.5`, far from any price of a short
  expiry.
- Of 95 SPXW butterfly failures, 83 had no arbitrage inside their strikes.
- With 201 fixed points, 675 stored slices had negative density inside their own
  strikes.
- With the two rules on different points, 1,106 of 1,346 stored surfaces showed
  crossings of 1e-7 to 6e-6.
- Real chains need about 1,200 steps to converge. The default limit is 500, so it is
  set to 5,000.
- After the rebuild on 2026-12-23, 1,081 of 1,082 sessions have a surface.

The full study is in [the surface coverage plan](../plans/surface-coverage.md).

## What would change it

Quotes, which would remove most of the crossings, or a model that fits all expiries
at once.
