# The coverage audit: what a complete day is, and when to fail

- **Status:** accepted
- **Date:** 2026-09; rate curve and default date 2026-09-22; surface by root 2026-12-23
- **Code:** `ingest/jobs/coverage_audit.py`

## Decision

- One job checks what a day should have landed. It fails when data is missing
  that somebody needs, and warns when the data can still be used.
- **Sweeps:** the gap and the count use only the sweeps from 09:30 to 30 minutes
  after the close. The sweeps at 09:05 and 16:35 have their own checks.
- **Flat files:** the partition must hold exactly the number of rows in the
  manifest.
- **Surface:** no SPXW is a failure. No SPX is a warning, and so is a dropped SPXW
  expiry of 45 days or less.
- **Rate curve:** up to 2 trading days old is normal. 3 to 5 is a warning, and
  more is a failure.
- **Stock bars** (`underlying_minute_bars`, `underlying_day_bars`): a hole
  is a warning while it can still be fetched. In the last 30 days before the
  vendor's limit it is a failure.
- **Disk:** under 180 days of space is a warning, under 60 a failure.
- **Default date:** the newest session whose next day has passed 12:15 ET.

## Why

**A job that never runs reports nothing.** SPX trades and the websocket capture
were both missing for a time while every log looked healthy.

**Three kinds of sweep share one partition.** The waits between them are longer
than the allowed gap of 180 seconds. A check over the whole partition warned every
day, and a sweep run by hand once gave a "29,493 s gap".

**The schedule does not know half days.** On a 13:00 close it still sweeps until
16:30. The audit counts those sweeps apart and never asks for them. A sweep job
that learns to stop early will then not fail.

**A doubled partition is not empty.** On 2026-09-04 and 2026-09-14 every flat-file
row was stored twice, and all the checks stayed green for days. The job writes one
file for each dataset and date, so the row count must be equal. `minute_aggs_v1` is
left out, because `reconcile` writes that partition again.

**Only SPXW is needed.** It carries the 5 to 45 day book and every feature.

**An old rate curve is silent.** The pricing code takes the newest curve before the
session, even if it is a week old. On 2026-09-21 the curve was three trading days
old and nothing said so. In twelve runs in September the newest curve was always
exactly 2 trading days old.

**Stock bars expire.** The vendor serves them for two years only. For a while
the box held four days, and older sessions were lost.

**The window follows today, not the audited date.** The vendor's limit does not
move when an old date is audited by hand.

**An audit can run too early.** A session's data is ready at 12:15 ET on the next
day. On 2026-09-22 a push at 11:55 ET failed the `box` workflow for a surface that
was not due yet.

**The busiest day sets the disk estimate.** Short days would make the space seem to
last longer.

## What would change it

A new dataset that the book or a feature reads.
