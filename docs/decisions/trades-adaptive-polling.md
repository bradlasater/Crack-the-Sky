# Poll quiet contracts less often

- **Status:** accepted
- **Date:** 2026-09-03
- **Code:** `ingest/jobs/trades_watchlist.py`

## Decision

- A contract that came back empty `n` times in a row is polled every
  `min(n, 4)` slots of five minutes. `TRADES_BACKOFF_MAX=1` turns this off.
- The last run of the day (16:25 ET or later) polls every contract.
- Rows are stored under the day of the trade, not the day of the poll.
- Rows for a day that the flat file already covers are dropped.

## Why

**Most polls found nothing.** The watchlist has about 9,100 contracts, but in a
median slot only about 850 trade. On 2026-09-03 a run took 248 of its 300
seconds, six runs were late and nine slots were skipped. The backoff cuts the
requests from 9,127 to about 3,700 a slot.

**It can delay a trade but never lose one.** A skipped poll does not move the
contract's cursor, so the next poll asks for everything since the last trade
seen. The cost is up to 20 minutes on the quietest contracts.

**The state file is only a hint.** `_meta/trades_poll_state.json` can be deleted
at any time. If it is broken, or from another day, every contract is polled. The
code catches every error there on purpose: a hint must never stop the job. A new
day must not start with yesterday's silence, because the open is when everything
trades again. Only the cursor file matters for correctness.

**The closing sweep is about time, not about filing.** Without it, a quiet
contract's last trades would arrive the next morning. It costs about 9,100
requests, or 150 seconds.

**Stored by trade date.** The first poll of a contract returns its whole
history. That once put 1,594,219 older trades, 87.6% of the partition's REST
rows, under 2026-09-01. On 2026-09-03 alone, 2,544 rows belonged to 165 earlier
sessions. The flat file already holds a more complete record of those days.

**"Covered" needs the file and the manifest entry.** `flatfile_pull` publishes
the file first and adds the entry later, and it can fail between the two. This
job runs at the same time. If it trusted the file alone, it could drop the only
good copy. An entry alone is not enough either, because the file may have been
pruned.

**Old contracts leave both state files.** Otherwise the cursor file grows
forever. A contract that comes back is polled from the start, which gives
duplicates but no gaps. With `--limit` nothing is removed, because that run did
not look at every contract.

## What would change it

A streaming trades feed, or a plan with one request for many contracts.
