# HAR-RV in logs as the first realized vol forecast

- **Status:** accepted as a baseline
- **Date:** 2026-09
- **Code:** `signals/har_rv.py`, `scripts/build_rv_forecast.py`

## Decision

- Corsi's HAR model on logs, with daily, weekly (5) and monthly (22) averages of
  the squared daily return.
- Horizons are 3, 5, 10, 21 and 32 sessions, about 4 to 45 calendar days.
- The uncertainty comes from the errors of the fit itself, read as a lognormal
  distribution.
- The fit for a date uses only targets that ended on or before that date.
- A missing session gives no value. It never gives a return over two days.

## Why

**Logs.** Realized vol has a long right tail. In levels, a few days would decide
the fit. In logs the band is a factor, and the result is a distribution and not
one number.

**The horizons** match the 5 to 45 day book.

**The mean needs a correction.** `rv_daily` contains `σ²/2`, so it is the average
of the variance and not the exponential of the average log.

**The band is a little too narrow,** because it uses errors from inside the
sample. That is fine for a baseline, and the backtester will measure it.

**No look into the future.** A test cuts the series at a date and checks that the
row for that date does not change.

**The calendar must join both files.** `history_audit` runs only on Saturdays, so
on most days the newest sessions are not in its file yet. The holiday window
covers them. With no calendar at all, as on a new box, rows are taken as
neighbours.

**Every row stores the number of BLAS threads,** see
[the thread pin](blas-thread-pin.md).

## What would change it

A forecast that beats it in the walk-forward backtest.
