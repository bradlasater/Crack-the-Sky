# Option trades have two sources, and a reader must choose one

- **Status:** accepted
- **Date:** 2026-09-03
- **Code:** `marketdata/catalog.py`, `ingest/jobs/trades_watchlist.py`

## Decision

- An `option_trades` partition can hold rows from two sources: the flat file and
  the REST poll. The column `src` says which.
- `read_partition` raises an error for this dataset unless the caller names a
  `src`, also on a day with no data yet.
- The flat file is the authority. REST trades are for the same day only.

## Why

The two sources describe the same trades, so reading both counts most volume
twice. On 2026-09-02, about 74% of the REST rows of that day matched a flat file
row exactly. The real overlap is higher, because the flat file rounds times to
milliseconds and REST does not.

No default is right. The flat file does not exist until the next day, and REST
is not complete. So the caller must decide.

The flat file arrives the next morning and is more complete. The REST rows are
there because they arrive the same day.

## What would change it

Two datasets, one for each source. That would change landed paths and every
reader, so it needs its own plan.
