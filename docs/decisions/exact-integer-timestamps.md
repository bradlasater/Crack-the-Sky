# Nanosecond timestamps never pass through a float

- **Status:** accepted
- **Date:** 2026-09
- **Code:** `ingest/jobs/flatfile_pull.py`, `ingest/jobs/trades_watchlist.py`

## Decision

Parse integer fields as integers. If the text ends in `.0`, cut that off as text.
Dates come from whole seconds (`ns // 10**9`).

## Why

A nanosecond time needs about 61 bits, and a float64 holds 53. `int(float(v))`
rounded the last bits without an error: 75% of the landed trade times were wrong,
by up to 128 ns. Bar times were right only by luck, because they are multiples of
60 seconds. A rounded time can also give the wrong date at midnight.

A plain Arrow cast refuses `"1.0"`, which the older parser accepted. So the zeros
are removed from the text first. Only a value with a real fraction still goes
through a float, and those numbers are small.

## What would change it

Nothing planned. New timestamp columns follow the same rule.
