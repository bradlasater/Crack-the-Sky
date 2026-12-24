# Backlog

Known problems that are still open. When one is fixed, delete its entry here;
the pull request and `git log` keep the history. New build work belongs in
[`docs/plans/build-plan.md`](plans/build-plan.md), not here.

Older lists: [the 2026-09 audit](archive/improvements-2026-09.md) and
[the 2026-12 quality pass](archive/quality-pass-2026-12.md). Part D of the
second one lists refactors that were declined, with the reasons.

## Wrong numbers

### Half days on the live path

- **Where:** `pricing/from_market.py`, `expiry_instant` and `year_fraction`.
- **Problem:** both can take a session calendar that moves a PM-settled expiry
  to the 13:00 ET early close, but no production caller passes one. Before a
  half day (2026-11-27, 2026-12-24), SPY and SPXW contracts that expire on it
  carry three hours of vol time that never trades. On the last evening before
  2026-12-24 their implied vol reads about 7% low. `drift_check` stays green,
  because it reprices with the same time.
- **Already done:** on the half day itself, `drift_check` reads the chain as of
  13:40 and counts that day's expiries as expired.
- **Next:** step 4 of [the calendar plan](plans/trading-day-calendar.md).

### Archive rebuild for AM-settled roots

- **Where:** landed `atm_term_structure` (SPX, VIX, VIXW) and `vol_surface`
  (SPX).
- **Problem:** the code stopped counting the expiry-day session for AM-settled
  roots on 2026-12-10. Rows landed before that still hold the old vol time,
  and their stamp does not show it.
- **Next:** rebuild both in full into a staging root, then swap, as in decision
  5 of [the calendar plan](plans/trading-day-calendar.md). Never use `--root`:
  each date's write replaces the whole file, so the other roots would be lost.

### Spot calibration is out of date

- **Where:** `_meta/spy_spot_calibration.json`, used by `signals/spot.py` and
  `signals/har_rv.py`.
- **Problem:** the "no Roll debias" result (11% of the median daily move) was
  measured on 2026-09-06. A fix on 2026-12-10 corrected an error that pushed
  the result toward "no debias".
- **Next:** run `scripts/build_spy_spot.py --calibrate-only`, then read the
  result again.

### The spot residual misses a dividend on the day before its ex-date

- **Where:** `signals/spot.py`, `load_dividends` with the as-of list.
- **Problem:** the vendor adds a dividend to the list only on its ex-date. On the
  day before, the parity price leaves it out. `resid` is about one dividend too
  low on 2026-09-17 (-1.93) and 2026-12-17 (-3.10). The stored price is right,
  because the bar was used. On a session with no bar the price would be wrong.
- **Next:** rebuild those rows with the newest list, or let the daily job read
  `declaration_date` from a source that announces dividends earlier.

## Data on the box to repair

Counted on 2026-12-23 without changing anything. Each of these partitions holds
two files from the same job, or from two jobs that should replace each other,
so a reader of the whole partition sees every row twice.

| Dataset | Dates | Extra rows |
|---|---|---|
| `option_minute_bars` | 2026-08-31 | 254,220 |
| `underlying_minute_bars` | 2026-09-04, 09-11, 09-14, 09-18, 11-25 | 853, 851, 892, 883, 952 |
| `underlying_day_bars` | 2026-09-04, 2026-11-25 | 4 each |
| `dividends` | 2026-09-08, 09-14, 09-17 | 78 each |

The doubled dividends did not change the landed `spy_spot` rows for those dates.
**Next:** move the older file of each pair to `_quarantine/`. The 2026-11-19
receipt of `purge_foreign_roots --apply` was checked too: it lists no file that
was moved out empty.

## Bugs

- **`flatfile_pull --limit N` marks the day as complete.** It writes N rows but
  records the full row count in the manifest, so later runs skip that day.
  `coverage_audit` does not notice this for minute bars.
- **`marketdata.validate` fails every stock dataset.** It runs the option
  ticker check on any column named `ticker`, for example in
  `underlying_day_bars`.
- **`contracts_sync --limit N` shrinks the universe.** The short file becomes
  the newest one for that underlying until the next full sync.
- **`purge_foreign_roots.py` can leave bad forwards after a crash.** It replaces
  the snapshot before the forwards. A second run then skips that snapshot,
  because it is already clean.
- **A second `ibkr_executions` run on one day duplicates fills.** It adds a file
  and does not replace the first one.
- **`drift_check.run_drift(data_root=None)` can mix two roots.** The surface
  check then reads `/data/massive`, while the chain follows `DATA_ROOT`. The
  scheduled job always passes a root.
- **A revised Treasury yield is ignored.** The first landed row for a date wins.

## Operations

### The BLAS pin can be overridden

- **Where:** `scripts/cronjob.sh` and the generated units.
- **Problem:** the pin of 8 threads is a fallback (`: "${VAR:=8}"`), and the
  units load `.env`. A thread variable in `.env` would change every scheduled
  fit while the source still says 8. Only `vol_surface` and `rv_forecast`
  record the count, in `blas_threads`. `.env` set no thread variable when this
  was found (2026-09).

### `box.yml` can hide a dead `coverage_audit` timer

- **Problem:** the workflow runs `coverage_audit` through the same wrapper as
  the timer. If the runner has the ping key, a push to any branch turns the
  check green, even when the 12:30 timer did not fire.

## Speed

- `scipy.stats.norm.cdf` and `.pdf` are slow for single numbers.
  `scipy.special.ndtr` is faster, but the last digits may move.
- The Newton solver in `pricing/iv.py` prices each step twice.

## Docs

- The image for the 404 page is missing. Put it at `docs/assets/deja.png`; the
  page looks complete without it.
