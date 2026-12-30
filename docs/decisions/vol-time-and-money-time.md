# Vol time counts sessions; money time counts calendar days

- **Status:** accepted; the live path still uses ACT/365 for both
- **Date:** 2026-09-06
- **Code:** `pricing/daycount.py`, `pricing/term_structure.py`,
  `pricing/surface.py`

## Decision

- **Vol time** is the T in `σ√T`. It counts trading sessions.
- **Money time** is the T in `e^(-rT)` and the tenor on the rate curve. It is
  always ACT/365, from `discount_year_fraction`.
- There is no shared `DAYS_PER_YEAR` constant. The day count is passed in.
- The closing-price path discounts with vol time. We accept that error for now.

## Why

Prices move when the market trades. A Saturday or Labor Day adds no variance.
Interest is paid on every day, so a session count would both shorten the discount
and read the wrong point on the curve. Neither error shows in the output.

One constant for both is how the two were mixed before.

**The part that is still mixed.** The Black-76 inversion takes one T. On the
closing-price path that is vol time, so the factor `e^(-rT)` uses it too. Only the
tenor for the curve is separate.

## Evidence

The relative price error is `r x |T_vol - T_money|`. At `r = 4.5%`:

| Case | Error |
|---|---|
| Friday to Monday | about 2e-4 |
| 4 days | 3.2e-4 |
| 67 days | 7.6e-4 |
| 67 days, AM-settled | up to 9.4e-4 |

An earlier comment said "2e-4 at most, and smaller further out". That was wrong:
holidays and the AM rule make it grow. It is still below the noise in a
closing price.

`GreeksConventions.trading_days` (252) is a different thing. It only changes the
unit of theta in the output.

## What would change it

A solver that takes two times. The change belongs to step 4 of the
[calendar plan](../plans/trading-day-calendar.md), which also moves the live path.
