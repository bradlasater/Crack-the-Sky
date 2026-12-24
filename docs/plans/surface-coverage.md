# Plan — close the `vol_surface` coverage gap

Written 2026-09-26 against `main` at `0acc0aa`. Found while building
`vol_features` (`docs/plans/features-v0.md`, "Blocked on surface
coverage"), which cannot run over history until this is fixed. Scope:
`pricing/surface.py`, its tests, `coverage_audit`'s `vol_surface` check,
a rebuild of `clean/vol_surface`, and the docs that describe the surface.

Status (2026-12-23): **all ten decisions are made. Steps 1–5b are built,
with tests, and step 6 has run over every session. Limits 1 and 2 are met.
Limit 3 is not met as written; step 6 says why. Limit 3 was accepted as it stands
on 2026-12-23, and the staged rebuild (step 7) was approved the same day. The swap
and the merge still need approval, and they must happen together.**

---

## The gap

`vol_surface` has **673 of 1,020 sessions**. Every input it is fit from
(`option_day_bars`, and the `atm_term_structure` and `spy_spot` built beside
it) has all 1,020. The 347 missing sessions are scattered across every year
from 2022 to August 2026, and none of the docs record the gap. The only trace
is "27 of the 660 sessions that fit cleanly" in the BLAS-pin measurement,
which states a count without saying it is two-thirds of the history.

The gap is not random. Ranking sessions by trailing 22-session SPY realised
vol, 29% of the calmest quartile is missing against 38% of each of the two
upper quartiles. Any backtest on the surface, or on the features built from
it, under-samples the sessions where a volatility strategy makes or loses the
most.

## What the diagnostic found

Every one of the 347 sessions was refit in memory, each root separately,
under the production thread pin (8), with nothing written. The script is
`scripts/diagnose_surface_coverage.py`; its per-session output is not
committed, since rerunning the script reproduces it.

**1. One root's failure discards the other.** `build_surfaces` fits the roots
in a loop, and any exception escapes the loop, so nothing is written for the
session. In **184 of the 347 sessions SPXW fits cleanly on its own**, and was
lost only because SPX failed. SPXW is the root the book and the features use.

| outcome, by session | sessions |
|---|---|
| SPX fails, SPXW fits | 184 |
| SPX fits, SPXW fails | 122 |
| both fail | 41 |

Per root, over the 347: SPX fails in 225 (134 calendar, 69 butterfly, 22 did
not converge); SPXW fails in 163 (56 calendar, 95 butterfly, 12 did not
converge).

**2. The two roots fail in different places.** *Corrected by step 1.* The
first version of this finding said nearly every failure was in a long-dated
expiry. That is true of SPX and false of SPXW. The step 1 rerun names the
failing expiry for every failure:

| root, failure | 1–7 | 8–45 | 46–180 | 181–400 | >400 DTE |
|---|---|---|---|---|---|
| SPX butterfly | 0 | 5 | 14 | 23 | 27 |
| SPX calendar (incl. floor) | 1 | 9 | 12 | 49 | 63 |
| SPX did not converge | 0 | 0 | 0 | 2 | 20 |
| SPXW butterfly | 27 | 62 | 4 | 2 | 0 |
| SPXW calendar | 17 | 34 | 4 | 1 | 0 |
| SPXW did not converge | 7 | 3 | 1 | 1 | 0 |

SPX fails in its LEAPS. **SPXW fails inside the book: 150 of its 163
failures are expiries of 45 days or less.** The earlier reading came from
the moneyness range printed in the butterfly error, which is the *padded*
check grid (finding 6), not the strikes the expiry was fit to.

Calendar rejections still sit deep in the wings for both roots: 97% at
`|k| > 0.5`, and the 51 SPXW ones in the book have a median `|k|` near 1.5,
far outside any short expiry's strikes (finding 3).

**3. The calendar check runs where no expiry has data.** Both the Surface
guard and the fit-time calendar floor evaluate on the session's *union*
grid, `[min k_min, max k_max]` over every expiry. That grid is set by the
LEAPS: its left edge is around −1.1 to −1.7 in recent months. A pair of
expiries is therefore compared far outside the strikes either was fit to.
1–7 DTE expiries reach a median `k_min` of −0.15, so for them almost the whole
grid is extrapolated SVI wing. No-arbitrage in total variance is a statement
about prices; the guard is enforcing it on a region no price was observed in,
and a slice's extrapolated wing is then asked to act as a hard floor for the
next one.

**4. September is not protected by anything the rebuild lacks.** At
August's rate (6 of 21 sessions missing), the 17 September sessions the
daily job has fit would lose about five, and they lost none (under a 1%
chance if nothing differs). The candidate was that the daily job and a
rebuild see different calendars. Step 1 refit all 17 September sessions
today, under today's calendar and code: **every one still fits**, for both
roots, and the six missing August sessions still fail. So the difference is
in the sessions themselves, not in how they were built, and nothing about
coverage depends on rebuild-versus-daily. Why September fits so cleanly is
left open; the fix does not need it.

**5. A rebuild reads a rate curve the daily job could not have seen.** The
same refit found that 27 of the 34 September (session, root) fits do **not**
reproduce the landed parameters, though the fit is deterministic. T and the
day-count stamp are identical on every slice; the discount rate is not
(3.81% landed against 3.91% refit, for 2026-09-10). `load_curve(d)` returns
the newest curve *dated* on or before `d`, scanning every partition. The
Treasury curve publishes two days late (the `dt=2026-09-10` partition holds
the curve dated 09-08), so:

- the daily job, fitting session `d` at 12:15 on `d+1`, sees curves dated up
  to `d−1`;
- a rebuild, run any time after `d+2`, finds the curve dated `d` itself.

That is a one-day look-ahead in every rebuild of every derived dataset that
prices off the curve: `vol_surface`, `atm_term_structure`, and anything
through `rate_for`. The live snapshot path runs on the day and is not
affected. The numbers barely move, because the rate enters the fit only
through the parity forward's discount factor, and a 10bp difference over a
few weeks is a relative change of about 1e-4. But it means the archive is
two things: the 660 sessions from the 09-08 rebuild used next-day curves,
the daily sessions since did not, and no rebuild can reproduce a daily
partition. A backtest's inputs would then quietly include a curve published
after the decision it informs. **Decision 5.**

**6. The butterfly check also runs far beyond the data.** It evaluates
Gatheral's g(k) on the fitted strikes padded by `G_PAD = 1.0` in `k` on each
side, a constant set in the first surface commit with no stated basis. For a
3-day SPXW expiry, whose strikes span roughly `k ∈ [−0.15, 0.05]` and whose
one-standard-deviation move is about 0.02 in `k`, that is a check out to
strikes at 32% and 286% of the forward, dozens of standard deviations past
any price. Recomputing the worst g(k) for each of the 95 SPXW butterfly
failures, from the parameters in its error:

| grid | pass |
|---|---|
| fitted strikes only | 83 / 95 |
| strikes ± 3 sd of the slice (`3·√w_min`) | 81 / 95 |
| strikes ± 0.25 | 50 / 95 |
| strikes ± 0.5 | 32 / 95 |
| strikes ± 1.0 (today) | 0 / 95 |

So 81 of the 95 are arbitrage-free wherever the smile is within three of its
own standard deviations of a quoted strike, and fail only in the
extrapolation. The remaining 12–14 have genuine arbitrage inside or near the
data, which is what dropping a slice (C) is for. These use the failing fit's
parameters, so a refit under a narrower grid may land slightly elsewhere;
step 6 measures the real outcome. 37 of the 95 also break Lee's asymptotic
wing-slope bound, `b(1 + |ρ|) ≤ 2`, which only binds infinitely far out.

**7. F's regressions are fits the old check should never have passed.**
*Found measuring step 3b; corrected 2026-09-27.* With B and F together,
SPXW fits in 280 of the 347 missing sessions (93.4% coverage before C), but
6 of the 30 previously good sessions in the check sample now fail SPXW (and
3 SPX), all on calendar crossings inside the data at `k ≈ 0.06–0.24`. Under
B alone all 30 fit. Traced on 2022-11-29, expiry 2022-12-07, fit under its
real calendar floor:

| | fit kept | a | b | ρ | σ | rms | min g, exact |
|---|---|---|---|---|---|---|---|
| unconstrained | — (goes to repair) | 0.0004 | 0.022 | −0.999 | 0.061 | 4.3e-5 | −0.010 |
| B alone | the repair's refit | 0.0004 | 0.021 | −0.999 | 0.059 | 4.4e-5 | −0.0004 |
| B + F | the repair's refit | −0.750 | 0.392 | −0.162 | 1.942 | 1.04e-4 | ≥ 0 |

The first version of this finding read the table the other way: that
`least_squares` stopped in a poor basin that F's narrower check let through,
and that the wide pad had rescued the better one. Tracing the fit showed
the opposite. The unconstrained fit is in the low-rms basin and violates
the butterfly condition under either pad, so both builds repair it. Under
B alone the repair kept a fit in that basin that still prices a negative
density, in a band at `k ≈ −0.176` to `−0.166` straddling the last quoted
put. The flat pad's 201 points sat 0.011 apart and stepped over it (finding
8). F's grid is five times denser over this slice, rejects that fit, and the
best feasible refit is the wide parabola. Its right edge sits too high for
the next expiry to clear inside the data, so the session fails at 12-08.

So G, which proposed keeping the best of the two candidates, would not
help: here both SLSQP starts are projected to the same flat anchor (the
calendar floor, peaking at 0.0038, admits no nearer point on either
segment), and both land in the parabola. Decision 7 waits on the
measurement after H.

**8. The butterfly check misses bands of negative density between its grid
points.** *Found 2026-09-27, tracing finding 7.* The check evaluated g(k)
at a fixed 201 points, whatever the range. Across the landed archive, on a
reference grid at 2e-5 spacing:

| | landed slices |
|---|---|
| all | 37,815 |
| negative density inside their own strikes | **675** (607 SPXW), in 331 sessions |
| of which inside the book (≤ 45 DTE) | 633 |
| negative density within the old 1.0 pad | 22,936 |

The worst are 2-day SPXW expiries, down to g = −0.0086 inside the data. A
denser lattice alone does not close it: over each slice's F range, a 0.0025
lattice still misses 97 of the 3,722 slices that violate there, 0.001
misses 22, and 0.0005 misses 8. The last misses are near-tangent dips about
0.001 wide (median g ≈ −5e-7), not tied to σ, so no fixed spacing is safe.
Minimising g between the neighbours of each grid-local minimum finds all
3,722 at the 0.0025 lattice, at 1.6 local minima per slice on average and
3 at most.

**9. Book holes are half the quotes and half the fitter.** *Found
2026-09-27, measuring step 4.* For the 377 measured sessions, each SPXW
book expiry's filtered OTM points were tested model-free, with prices
recomputed from the implied variances the fit sees: the share of
three-strike butterflies below −0.10 index points, and the share of points
whose call price at fixed forward-moneyness sits more than 0.10 below an
earlier expiry's.

| median per expiry | kept (9,662) | dropped: calendar (121) | dropped: butterfly (138) |
|---|---|---|---|
| butterflies below −0.10 | 35% | 41% | 15% |
| points below an earlier expiry | 18% | 46% | 0% |

The quotes are arbitrageable everywhere, kept slices included. Day-bar
closes are each strike's last trade, often hours stale: on 2023-03-16 one
strike's close implies 39% vol between neighbours at 27%. SVI smooths
through that. The calendar drops are slices whose quotes cross earlier
expiries far more than kept slices do at the same DTE (34% vs 5% at 6–15
DTE, 53% vs 28% at 16–45), so dropping them follows the data. The butterfly
drops are not: their quotes are cleaner than kept slices'. Refitting all 138
on their own:

| butterfly drop | ≤ 1 DTE | 2–5 DTE | 6–45 DTE | all |
|---|---|---|---|---|
| fits cleanly alone; fails only under the chain's calendar floor | 2 | 44 | 25 | 71 |
| repair returns nothing feasible | 4 | 36 | 22 | 62 |
| repair lands past `REPAIR_MAX_REL_RMS` | 4 | 0 | 1 | 5 |

The 62 are an optimiser failure, not infeasibility: the flat slice
satisfies the butterfly condition, so a feasible fit always exists, and
SLSQP ends outside the feasible region. The 71 are the chain: an earlier
slice fit to stale quotes sets a floor the later one cannot clear together
with its own butterfly condition, and the later one is dropped whichever is
wrong. `option_minute_bars` covers all 1,021 sessions, so synchronous marks
(each strike's last trade in the closing minutes, the forward from parity
in the same window) are possible for the whole history.

---

## The fix

In order of what they recover and how contained they are.

**A. Fit each root on its own.** A root that fails is logged and skipped;
the others still land. Recovers the 184 sessions outright, with no change to
any fitted number. `coverage_audit`'s `vol_surface` check keeps FAILing on a
missing SPXW (the book's root) and **WARNs** on a missing SPX, since nothing
downstream needs SPX today. **Decision 1.**

**B. Check calendar arbitrage where both expiries have data.** For each
adjacent pair, both the Surface guard and the fit-time floor evaluate on the
*overlap* of the two fitted ranges, `[max(k_min), min(k_max)]`, not the
union grid. That removes the comparisons in extrapolated wings (the 97% at
`|k| > 0.5` are the target) and the floors that have no feasible seed. The
cost, stated plainly: the surface no longer promises calendar-arbitrage-free
wings *beyond the data*. Every consumer today reads inside the data. The
features read `k = 0`, and drift_check's off-ATM canary reads quoted strikes.
The docstrings will say so, and `Surface.vol`/`total_variance` keep raising
or holding flat exactly as now. **Decision 2.**

**C. Drop a slice that cannot be fit, not the session.** A slice that fails
to converge or fails the butterfly guard even after repair is dropped and
logged, and the calendar chain continues from the previous kept slice. A
session still fails if it keeps no slice. Every kept slice passes the same
guards as now, so nothing weaker lands. The dropped count is logged per
session, and `coverage_audit` WARNs when a session drops a slice inside the
book (≤ 45 DTE), since a hole there would move a feature's interpolation
bracket. **Decision 3:** log-only, or a per-session record in the dataset.

**D. Stop fitting expiries nobody reads (optional).** Fitting only up to a
DTE cap (e.g. 400 days) would remove most failing slices at the source and
make the fit faster. It also narrows the union grid for any consumer still
reading it. With B and C in place it is not needed for coverage, so it is a
scope decision, not a fix. **Decision 4.**

**E. Read the curve as the daily job would have (finding 5).** Give
`load_curve` an availability cut-off: for session `d`, only partitions
landed by the morning of the next session (`dt ≤ d+1`, since each
partition lands at 08:20). Every derived builder passes it, and the daily
job's behaviour is unchanged by construction. This is not coverage, but it
has to land before step 7's rebuild, or the rebuilt archive carries the
look-ahead forward. **Decision 5.**

**F. Check the butterfly condition near the data, on the slice's own scale
(finding 6).** Replace the flat `G_PAD = 1.0` with a pad of three of the
slice's standard deviations, `3·√w_min` where `w_min` is the SVI minimum
total variance, used by both the guard and the constrained refit. A 3-day
expiry is then checked about 0.06 past its strikes, a two-year one at 18%
vol about 0.75, close to today's pad. The cost is the same kind as B's: no butterfly promise
in the far extrapolated wing of a short expiry. Lee's wing-slope bound stays
a logged diagnostic, not a rejection. **Decision 6.**

**G. Keep the best fit, not the first feasible one (finding 7).** Always
run both starting points the repair already uses (the unconstrained optimum
and the projected data seed) and keep whichever feasible candidate has the
lower RMS, rather than accepting the unconstrained fit whenever it passes
the guards. Deterministic, since the seeds are. The cost is an SLSQP solve
per slice instead of only per violating slice, so fits get slower; step 6
measures by how much. It changes the parameters of any slice where the
repair's basin is better, including slices in sessions that fit today, so
it lands before the rebuild like everything else here. **Decision 7.** *Its premise did not survive tracing (finding 7,
corrected): it does not recover the traced session. Built but not committed;
kept or dropped on the step 6 numbers after H.*

**H. Make the butterfly check exact over its range (finding 8).** Evaluate
g on the `K_STEP` lattice across the padded range, plus both ends, instead
of a fixed 201 points, and minimise g between the neighbours of every local
minimum on it. The guard, the feasibility checks and the repair's seed
projection all use that minimum. The constrained refit still constrains g
at the lattice points, with its margin; a refit that dips below zero
between them is infeasible and is not kept. This tightens the check rather
than loosening it, so it will cost coverage before C recovers it, and it
changes fits in sessions that land today, so it lands before the rebuild.
**Decision 8.**

**I. Fit synchronous marks, not day-bar closes (finding 9).** Build each
strike's price from `option_minute_bars` inside a closing window, and imply
the forward from parity in the same window. Measured on 40 sampled
sessions (113,682 book strikes the fit uses today, 99% present in the
minute bars): a strike's last trade is a median 36 minutes before the
close, and 10% are over five hours stale.

| | last trade to close, median | traded in the last 15 / 30 min |
|---|---|---|
| ≤ 5 DTE | 2 min | 78% / 84% |
| 6–15 DTE | 20 min | 45% / 57% |
| 16–45 DTE | 75 min | 22% / 33% |

| window | strikes kept | book expiries still fittable (of 1,039) |
|---|---|---|
| last 15 min | 37% | 882 |
| last 30 min | 47% | 963 |
| last 60 min | 59% | 1,007 |

The stalest band, 16–45 DTE, is where 97 of the 121 calendar drops sit.
The cost is thinner chains, most of all past two weeks, and every fitted
number changes. **Decision 10: yes, with a 60-minute window.** Step 5a has the
measurement and what was built.

What is *not* proposed: loosening the butterfly tolerance (`G_TOL`),
raising the arbitrage repair budget, or holding a failed slice's parameters
from a neighbour. B and F do change what the checks promise: both stop
enforcing no-arbitrage in extrapolated wings no price was observed in. Every
slice that lands still passes both checks everywhere near its data.

---

## Steps

**Step 1 — measure, and settle the September question.** Commit the
diagnostic as `scripts/diagnose_surface_coverage.py` (in-memory refit per
root, per-expiry failure record, nothing written). Extend it to name the
failing expiry and its DTE for every failure. Then test the calendar
hypothesis in finding 4: refit a sample of the missing August sessions with
the holiday horizon as it stood the next morning. Record the result here
before any fix lands, because it decides whether the rebuild also needs a
point-in-time calendar.

**Step 1 results (2026-09-26). Done.** The diagnostic is committed. The
September refit settled finding 4 and surfaced finding 5; the per-expiry
rerun corrected finding 2 and surfaced finding 6.

**Step 2 — A: independent roots.** `build_surfaces` catches a root's failure,
logs it and continues; `build_for_date` raises only when no root fits.
`coverage_audit`: FAIL on missing SPXW, WARN on missing SPX. Tests: one
root raising still lands the other; no root raises.
**Done 2026-09-26.** `pricing.surface.build_session` reads the day bars and
curve once and fits each root on its own, returning what landed and why the
rest did not. The scheduled job and `scripts/build_surface.py` go through it;
`build_for_date` stays strict for the diagnostic. On 2022-09-01, a lost
session, SPXW now lands 28 slices while SPX's butterfly failure is reported
beside it. Nothing changes for a session where both roots already fit.

**Step 3 — B: overlap-grid calendar check** in `Surface._check_calendar` and
the fit-time floor. Tests: a pair crossing only outside their overlap is
accepted; a crossing inside the overlap is still rejected (the existing
calendar tests must still pass unchanged); a disjoint pair (no overlap) is
accepted with nothing to compare, and says so in the log.

**Step 3 as built (2026-09-26): two changes from the text above.**

- **Every pair, not only neighbours.** On the union grid, checking adjacent
  pairs was enough: every pair shared one grid, so `w₁ ≤ w₂ ≤ w₃` at each
  point carried through. On overlaps it does not: a strike covered by
  expiries 1 and 3 but not 2 would never be compared. The guard compares
  every pair on its overlap, and the fit-time floor is the highest earlier
  slice wherever that slice has data.
- **One shared lattice.** The first cut sampled the floor on the new slice's
  own range and the guard on each pair's overlap, two different point sets.
  Loading the 673 landed sessions under it rejected 1,106 of 1,346
  root-surfaces, all on hairline crossings (1e-7 to 6e-6 in total variance)
  between one grid's points that the other never constrained. The old
  design had avoided this by using one grid for both. The fix keeps that
  property: floor and guard both evaluate only at multiples of
  `K_STEP = 0.0025` in `k` inside the relevant range, so a slice fit to
  clear the floor passes the guard at the same points.

**Step 3 measured (2026-09-26).** Refit under the new code, in memory:

- *30 randomly chosen landed sessions:* all 30 still fit, both roots.
- *The 181 sessions with a calendar rejection:* SPXW now fits in 173 (110
  before). By root: SPXW's 56 calendar failures leave 5; SPX's 134 (129
  calendar, 5 floor) leave 6. Eighteen butterfly failures also clear,
  because the refits land differently once the wing floor is gone.
- *Remaining calendar failures (12, 5 of them SPXW)* are mostly inside the
  data, e.g. 2022-09-21 SPX at 30 DTE drops 0.076 at `k = 0.015`. Those are
  genuine crossings for C to drop.
- *Two regressions, both SPX:* sessions that fit before and now fail the
  all-pairs check, which finds crossings between non-adjacent expiries the
  old adjacent check could not see. A missing SPX is a WARN.

**Consequence for deploying.** The landed archive was fit against the old
union grid's points, so the new guard rejects most of it on load (1,134 of
1,346 root-surfaces), and anything that reads the surface would fail on
old partitions. The code and the rebuilt archive therefore have to go live
together, through step 7's staged rebuild and swap, the same constraint the
`daycount` and `blas_threads` changes had. Rollback likewise means both.

**Step 3b — F: slice-scaled butterfly pad** in `_butterfly_grid`
and its callers. Tests: a short slice with arbitrage only past three
standard deviations of its strikes is accepted; arbitrage inside that range
is still rejected, and still repaired where the repair holds; a long slice's
pad stays near today's.

**Step 3c — H: exact butterfly check** in `_butterfly_grid`, `_min_g` and
`_check_butterfly`. Tests: the grid is the lattice plus its ends; the
2022-12-07 fit that stepped over the old grid is rejected; a real
near-tangent dip that the grid's own points miss is rejected; on a clean
smile the refined minimum matches a dense grid.
**Built 2026-09-27.**

**Step 3c measured (2026-09-27).** B + F + H, refit in memory:

| | SPXW fits | SPX fits |
|---|---|---|
| 347 missing sessions, B + F | 280 | 309 |
| 347 missing sessions, B + F + H | **204** (82 lost, 6 gained) | 295 (17 lost, 3 gained) |
| 30 landed sessions, B + F + H | 21 | 28 |

SPXW's 143 failures by cause and the failing expiry's DTE. The diagnostic
records only the first failing expiry of each session, so a session may
hold more:

| | ≤ 5 DTE | 6–45 DTE | > 45 DTE |
|---|---|---|---|
| butterfly (90) | 67 | 23 | 0 |
| calendar or no convergence (53) | 10 | 31 | 12 |

So H costs what the check had been missing: the lost sessions are mostly
fits that passed only between grid points, three-quarters of them expiries
five days or less out. They are single slices, which C drops. What C leaves
is holes at the short end of the book, and the features must interpolate
across them or report the tenor missing. 2022-11-29, finding 7's session,
now fits (34 slices). Fits take about 20% longer per session.

**Step 4 — C: drop-a-slice.** Tests: a non-converging middle slice is
dropped and the chain floors off its predecessor; a session whose every
slice fails still raises; dropped book-tenor slices surface in the audit.
**Built 2026-09-27.** `build_surfaces` drops a slice that raises
`SurfaceError` or cannot clear the calendar floor of the slices already
kept, and records it on `Surface.dropped`. The floor case drops the *later*
slice of a crossing pair, because the chain is fit in expiry order. The job
logs a `surface_slice_dropped` event per drop; `coverage_audit` reads the
last completed run's log and WARNs on an SPXW drop at ≤ 45 DTE (decision 3).
`scripts/build_surface.py` prints each drop, since a rebuild writes no run
log, and the diagnostic records them per session in place of the failing
expiry.

**Step 4 measured (2026-09-27).** B + F + H + C, refit in memory:

| | SPXW lands | SPX lands | SPXW sessions with a book drop (≤ 45 DTE) | SPXW book slices dropped |
|---|---|---|---|---|
| 347 missing sessions | **347** | 347 | 127 (37%) | 259 |
| 30 landed sessions | 30 | 30 | 8 (27%) | 13 |

The SPXW book drops in the missing sessions are 129 butterfly, 117
calendar and 13 non-converging slices. SPX's 63 drops are all but two past
the book. Which of them the features would feel, mapping each dropped
expiry to its bus/252 session count against the five feature tenors (3, 5,
10, 21 and 32 sessions):

| | missing sessions | landed sample |
|---|---|---|
| a dropped slice exactly on a tenor | 49 (3: 34, 5: 12, 10: 3, 21: 6) | 5 (3: 3, 5: 2, 10: 1) |
| a dropped slice within one session of a tenor | 93 | 6 |

So C recovers every session, and step 6's 99% bar will pass by
construction; it no longer measures what matters. What matters is the book
holes: about a third of sessions lose a book slice, and one in seven loses
one exactly on a feature tenor, mostly the 3-session tenor. The features
then interpolate across the hole or report the tenor missing
(`features-v0.md`, "complete or absent"). Whether that rate is acceptable,
or needs a further fix before the rebuild, is decision 9. Refits took about
16 s per session.

**Step 5a — I: closing prices, measured then built (2026-12-23).**

*How it was measured.* SPXW was refit in 376 sessions, three times each: from
day-bar closes, from the last 30 minutes, and from the last 60. The sessions
are 346 of the 347 missing ones, plus the 30 landed ones sampled in step 3. The
one left out is 2024-08-05: the vendor's minute bars and trades both stop at
13:15 on a full trading day, so there is nothing to price it from. Expiries
past 120 days were not fit, which changes nothing below that. An expiry counts
as lost if the day closes had enough strikes to fit it and no slice landed.

| SPXW, ≤ 45 DTE | day closes | 30 min | 60 min |
|---|---|---|---|
| sessions that lose an expiry exactly on a feature tenor | 1.9% | 7.4% | **1.1%** |
| tenor rows missing | 0.1% | 0.1% | **0%** |
| expiries lost | 1.1% | 6.5% | 2.4% |
| expiries lost, calmest / most volatile quartile | 0.1% / 1.7% | 8.1% / 7.5% | 3.2% / 3.1% |
| sessions where the fitter drops a slice | 19 | 9 | **3** |
| error against last-15-minute prices, vol points, median / p90 | 0.58 / 1.38 | 0.41 / 1.00 | 0.44 / 1.01 |

The last row uses 76 of the sessions. The tenor row for 60 minutes rests on
only 4 sessions, 3 of them volatile, so step 6 must check that split again on
the full history.

What decided it:

- **Day closes fail in groups.** In 7 sessions they lose 5 to 22 near expiries
  at once (2024-04-22 and 2025-04-09 are two). Both windows lose none there.
- **30 minutes is too thin.** It is no more accurate than 60, and it loses
  almost three times as many expiries.
- **The 60-minute losses are thin chains, not bad fits:** 236 of the 237 are at
  16–45 DTE. ATM vol moves by a median 0.2 points from the day closes.

These counts are far below the 37% in step 4. Most of that difference is the
last fitter fix (`95ba49a`), which came after step 4 was measured: on the same
16 sessions, the older code dropped a near expiry in 5 and the current code in 1.

*The forward rule.* The first proposal was to skip an expiry with too few
call/put pairs. In 10 sessions that lost 15% of book expiries at 60 minutes.
Reading the forward off the neighbouring expiries keeps 98% of them. To test
it, known forwards were hidden and filled back in, on 121 sessions:

| error, basis points, ≤ 45 DTE | median | p90 |
|---|---|---|
| SPY | 2 | 9 |
| SPX | 5 | 13 |
| SPXW | 3 | 13 |
| VIX | 180 | 387 |
| VIXW | 75 | 246 |

VIX and VIXW therefore keep plain parity: each of their forwards is its own VX
future, not a point on one smooth curve.

*What it costs `atm_term_structure`.* A row needs one strike with both a call
and a put. Fewer strikes have both inside an hour, so rows are lost. Over all
1,081 sessions, compared with the landed rows:

| rows kept | 1–45 DTE | > 45 DTE |
|---|---|---|
| SPY | 100% | 88% |
| SPX | 97% | 67% |
| SPXW | 86% | 60% |
| VIX | 97% | 63% |
| VIXW | 74% | — |

The rows that stay are better: on 121 sampled sessions, for SPXW up to 45 DTE,
the p90 gap between the call's and the put's vol falls from 1.85 points to 0.43. `spy_spot` is the only
job that reads this dataset. It uses the nearest SPY expiry, where nothing is
lost.

*What was built.* `pricing/closing_marks.py` gives both builders their prices
and forwards. It refuses a partition that holds only the live capture, a tape
that ends early (2024-08-05), and a tape that does not match the expected
close. Past half days are recorded nowhere on disk, so they come from the NYSE
rule, which matches all ten on the tape. On 11 of the measured sessions the
shipped code gives exactly the fits measured above. Rows now carry
`src = close_60m`.

*What changes for the daily jobs.* Day bars also arrive over REST the same
evening, so until now both jobs could run without the flat file. Now they
cannot: they fail and retry every 30 minutes until it lands, like
`coverage_audit`.

**Step 5b — E:** the curve cut-off in `ingest/common/rates.py`,
passed by `pricing.surface`, `pricing.term_structure` and `rate_for`'s
derived callers. Tests: a curve landed after `d+1` is invisible to `d`; the
daily path picks the same curve it picks today. `atm_term_structure` and
`spy_spot` then need the same staged rebuild as the surface.
**Built 2026-12-23** as `load_session_curve(d)`: the newest curve that had
landed by the calendar day after `d`. The plan's rule needed one addition. All
curves up to 2026-08-28 landed together on 2026-09-01, so for those the
partition date says nothing. They get an estimated landing date, the second
curve date after their own. That is what the live curves do, including around
bond-market holidays, where a count of weekdays is wrong. Checked against the
rates stamped on the landed rows since 2026-08-24: 127 partitions match. The 37
that do not were all written later than the usual noon run, by a rebuild or by
the rerun after a holiday, and so saw a newer curve.

**Step 6 — measure again.** Rerun the step 1 diagnostic over **all 1,020
sessions** under the new code. *(Now 1,082 sessions. Decision 9 replaced the
bar below, because the 99% now passes by construction and every fitted number
changes under I. The three limits in decision 9 are the bar.)* Acceptance: SPXW lands in at least 99% of
sessions; no book-tenor (≤ 45 DTE) slice changes for a session that already
landed, beyond what B changes by design (reported, not assumed); and the
volatility-quartile skew in the missing sessions is gone. If SPXW falls
short, stop and report rather than loosen a guard.

**Step 6 results (2026-12-23).** Every session from 2022-08-31 to 2026-12-22
was built in memory with the code in `b799a10`. 1,081 of 1,082 give both an SPXW
and an SPX surface. The other is 2024-08-05, refused because its tape stops at
13:15. The fitter drops a book slice in 12 sessions.

| limit (decision 9) | result | met? |
|---|---|---|
| at most 5% of sessions lose an expiry on a feature tenor | 7 of 1,081 (0.65%) | yes |
| at most 1% of tenor rows missing | 0 of 5,405 | yes |
| holes no more common in volatile markets | see below | **not as written** |

| sessions by SPY volatility | calmest | 2nd | 3rd | most volatile |
|---|---|---|---|---|
| lose an expiry on a feature tenor | 0 of 265 | 1 of 265 | 1 of 265 | **5 of 264** |
| book expiries lost | 2.5% | 1.6% | 1.8% | 2.6% |

Counting every lost expiry, the calmest and the most volatile quarter are the
same. Counting only losses on a tenor, the most volatile quarter has more, and
that is unlikely to be chance (p = 0.012 against the other three).

The cause looks like the calendar more than the volatility. Four of the seven
are from October 2022 to January 2023, when 80 of 83 sessions were in the most
volatile quarter and few contracts traded in the expiries that were lost: 2 to
6 in the last hour. From February 2023 on it is 1 of 184 volatile sessions
against 2 of 792 others.

The effect on a feature is small. All seven are at the 21-session tenor, and in
every one it is still read between expiries at most 4 sessions apart. In one
(2024-12-06) nothing is lost at all: 2025-01-09 was a market closure, so the
expiry before it has the same session count. To size the error, the 21-session
expiry was hidden in every session that has one and read off its neighbours:

| error in 21-session ATM vol, points | calmest | 2nd | 3rd | most volatile |
|---|---|---|---|---|
| median | 0.10 | 0.09 | 0.10 | 0.15 |
| p90 | 0.25 | 0.27 | 0.34 | 0.50 |

For comparison, the prices themselves carry a median error of about 0.44 points
(step 5a). The worst single case is 6 points.

**Step 7 — rebuild and swap.** Every session's chain can change under B, so
this is a full rebuild. It follows the calendar plan's decision-5 procedure:
rebuild into staging, verify every partition, swap outside the Tue–Sat
12:00–12:30 window with `surface`/`coverage_audit` stopped, and keep the old
tree until a week of jobs is clean. `vol_features` has not landed yet, and
drift_check reads only T-1.

*(Corrected 2026-12-23.)* Four datasets change, not one, and they must be
rebuilt in this order: `atm_term_structure`, then `spy_spot` (838 of its 1,082
rows are derived from the SPY term structure), then `rv_forecast` (fit on
`spy_spot`); and `vol_surface`. All four are swapped together.
`_meta/spy_spot_calibration.json` belongs to `spy_spot` and moves with it.
2024-08-05 will have no surface and no ATM rows, so `spy_spot` cannot derive
that day either, and the gap would also remove 23 days of `rv_forecast`.
**Decided 2026-12-23:** use the published SPY close, 517.38, with its own source
label (`PUBLISHED_CLOSES` in `signals/spot.py`). Today's row says 519.85,
because it was derived from the cut-off file.

**Step 8 — docs.** `docs/pricing.html` (the guard's grid, the drop rule, the
per-root rule), `docs/ingest.html` (the audit check), IMPROVEMENTS.md (the
gap as a found-and-fixed entry), and `features-v0.md`'s blocked section.
**Done 2026-12-23**, except `features-v0.md`, which is on the branch of #87.

---

## Decisions — resolved 2026-09-26, 2026-09-27 and 2026-12-23

1. **Per-root landing.** Land whichever roots fit; FAIL on missing SPXW,
   WARN on missing SPX? **Yes.**
2. **Overlap grid.** Check calendar arbitrage only where both expiries of a
   pair have data, accepting that the extrapolated wings carry no calendar
   guarantee? **Yes.**
3. **Dropped slices.** Log them only, or also record a per-session count in
   the dataset? **Log plus the audit WARN**; a column would be a schema
   change for a diagnostic.
4. **DTE cap.** Stop fitting past ~400 DTE? **Not now**; decide after step 6
   shows what B and C leave.
5. **Point-in-time curve.** Fix the one-day curve look-ahead in this plan,
   before the rebuild? **Yes, as E** (resolved 2026-09-26). The surface
   rebuild is happening anyway, and doing it without E would bake the
   look-ahead into 1,020 fresh partitions.
6. **Slice-scaled butterfly pad.** Check g(k) out to three of the
   slice's standard deviations past its strikes, instead of a flat 1.0 in
   `k`? **Yes, as F** (resolved 2026-09-26). It recovers about 81 of the 95
   SPXW butterfly failures, most of them inside the book, which C would
   otherwise drop and leave as holes in the features' grid.
7. **Best-of-candidates fit.** Keep the lowest-RMS feasible fit across both
   starting points, rather than the first fit that passes (G)? **No**
   (resolved 2026-12-23). The case it was for turned out to be a fit with a
   negative density (finding 7), so G does not recover it. With H and I in
   place the fitter drops a book slice in only 3 of 376 sessions, which does
   not justify a second solve on every slice.
8. **Exact butterfly check.** Check g between grid points, not only at them
   (H), accepting that fits which only passed by aliasing will now fail and
   fall to C? **Yes, as H** (resolved 2026-09-27).
9. **Book holes.** Accept the holes that are left and let the features
   interpolate or report the tenor missing? **Yes, at the 60-minute rate**
   (resolved 2026-12-23), with three limits that step 6 must meet over the
   full history before the rebuild:
   - at most 5% of sessions lose an expiry exactly on a feature tenor
     (3, 5, 10, 21 or 32 sessions);
   - at most 1% of tenor rows are missing;
   - holes are no more common in volatile markets than in calm ones.
10. **Closing prices from the same hour.** Adopt I before the rebuild?
    **Yes** (resolved 2026-12-23): the last 60 minutes before the close, with
    half days on their own close; the last minute-bar close in it; no price for
    a strike with no trade in it, and no fallback to the day close; a forward
    read off the neighbouring expiries when an expiry has fewer than 3
    call/put pairs (not for VIX and VIXW); and `atm_term_structure` moves to the
    same prices.
