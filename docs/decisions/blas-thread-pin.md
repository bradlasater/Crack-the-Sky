# Always fit with 8 BLAS threads, and store the number

- **Status:** accepted
- **Date:** 2026-09-04; 8 threads since 2026-09-08
- **Code:** `scripts/cronjob.sh`, `scripts/build_surface.py`,
  `scripts/build_rv_forecast.py`, `pricing/surface.py` (`blas_thread_pin`)

## Decision

- Every writer sets the thread count to 8, but only when it is not set already.
- The archive scripts set it before numpy is imported.
- `vol_surface` and `rv_forecast` rows store the number in `blas_threads`.

## Why

**The surface fit gives other numbers with another thread count.** The optimizer
stops at a different point that fits equally well. The backtester could not
reproduce such parameters, and a rebuild could not be compared with the original.

**Why 8.** Any fixed number makes the fit repeatable, so the choice depends on
how well the fit works. The first value, 1, was only a default and was worse.

**It does not depend on the machine.** It is a number of threads, not of cores.
The other jobs lose nothing: the option trees use plain numpy without BLAS.

**Before numpy.** OpenBLAS reads the number once, when the library loads.

**An override is allowed and visible.** The units read `.env`, so a thread
variable there changes every scheduled fit. The `blas_threads` column shows it.
This gap is in the [backlog](../backlog.md).

## Evidence

- 2026-09-04, 1 thread against 8, same code and data: 397 of 720 `vol_surface`
  values changed. `svi_rho` moved by up to 2.24e-03 relative, `rms_error` by less
  than 1e-09.
- 2026-09-08, full archive: with 1 thread, 27 of the 660 sessions that fit at 8
  failed an arbitrage check. In 8 of those 27, `svi_b` stopped at its limit of 10.

`tests/test_thread_pin.py` checks that all writers use the same number.

## What would change it

A fit whose result does not depend on the order of the additions.
