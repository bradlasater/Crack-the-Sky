# Backfills: which end first, and no pings from runs by hand

- **Status:** accepted
- **Date:** 2026-09
- **Code:** `scripts/backfill.sh`, `scripts/refilter.sh`, `scripts/repair.sh`,
  `scripts/backfill_underlying.py`

## Decision

- Option flat files are loaded newest first.
- Stock bars are loaded oldest first.
- A date is done when the manifest shows rows for all three datasets.
- One bad date does not stop the run, but the exit code is then not zero.
- The shell scripts turn all pings off. `backfill_underlying.py` has its own check.

## Why

**The two sources lose data at different ends.** Option files do not expire, so
an interrupted run should leave the recent history, which the 5 to 45 day book
needs. Stock bars are open only for about the last two years, and every day one
more session is lost. On 2026-09-03 the API returned 2024-09-03 and refused
2024-06-03. So the oldest one is worth the most.

**The limit moves with today, not with the end date of the run.** If it were
measured from the end date, an old end date would ask for sessions that are gone,
and a future one would skip sessions that are still open.

**Trading days come from the manifest.** `holidays.json` has no holidays from before 2027, and
a request for Christmas costs one call to a limited endpoint.

**An empty answer is tried again and then counted.** The job writes nothing for
it, so it looks the same as success, while a session that will expire is missing.

**A 403 is normal at the old end.** A file permission error on our own disk is not
the same and must stop the run.

**No pings from the shell scripts.** The jobs read `.env`, and a run by hand would
turn a production check green or red. An empty key in the environment wins over
`.env`. `HEALTHCHECKS_PING_URL` must be empty too, or the settings refuse to load.

**The stock backfill needs its own check.** Without one, a dead backfill shows
only when a gap is 30 days from being lost.

**Parallel work belongs in the backfill** (4 workers). The daily jobs share one
rate limit and would gain nothing. Workers write the manifest under a file lock.

## What would change it

A plan with a longer history of stock bars.
