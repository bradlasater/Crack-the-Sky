# The vendor's own files say which past days were sessions

- **Status:** accepted
- **Date:** 2026-09; the rule for recent days 2026-12
- **Code:** `ingest/jobs/history_audit.py`, `ingest/jobs/flatfile_pull.py`,
  `ingest/common/market_gate.py`

## Decision

- A date is a session if the vendor published a trades file for it.
- Only dates with nothing on disk are asked. Answers are kept in
  `_meta/trading_days.json`.
- A 404 for a recent day counts as a holiday only with more evidence: the
  vendor's holiday list, a later session in the same audit, or seven days.
- Any other error means "unknown", never "holiday".

## Why

**The daily audit looks only at yesterday.** 19 trading days between 2023-02-15
and 2023-04-04 were missing while every daily check passed. A person found them
by chance.

**The holiday file knows only the future.** It comes from
`/v1/marketstatus/upcoming`. A fixed list of holidays would miss special
closures, such as a national day of mourning.

**A recent 404 can mean "not published yet".** Saving it as a holiday would stop
the question forever, and a real gap would never show.

**But waiting a week is not always possible.** The audit runs on Saturdays. A
holiday that is not saved leaves the holiday file on Sunday. The pricing calendar
then has no answer for that day, and the signal jobs fail all week. The vendor
publishes in date order, so a later session is good evidence.

## What would change it

A vendor endpoint with past market days.
