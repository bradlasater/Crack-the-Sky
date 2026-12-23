# Late flat files: fail the run, then repair the last ten sessions

- **Status:** accepted
- **Date:** 2026-09-19
- **Code:** `ingest/jobs/flatfile_pull.py`

## Decision

- For yesterday's file, wait until 12:00 ET. If it is still missing, the run
  fails and systemd tries again during the afternoon.
- For an older date, a 404 is an answer: record it and go on.
- Only "late" is a failure. "Absent", "not entitled" and "dry run" exit 0.
- The scheduled run first checks the last ten sessions and pulls what is missing.
- A dataset that is already in the manifest is not pulled again.

## Why

**The incident.** On 2026-09-15 the vendor published two of the three files for
2026-09-14 after 12:00. The run exited 0 with two datasets missing. Nothing
looked at that date again, because the job only asks for the day before.

**The sweep repairs; it does not raise for a missing file.** A day that the
vendor never fills would otherwise fail the job forever, hide a new failure and
use up the restarts. `history_audit` already alerts every week on a gap that
stays. A pull that *crashes* is different: it is a bad file or a bug. The sweep
goes on, yesterday's data still lands, and then the run fails.

**The sweep looks only at half-landed dates.** The vendor publishes nothing on a
closed day. So a date with one or two of the three datasets was a session, and
the rest is missing. A date with none could be a holiday, and `history_audit`
decides that.

**The sweep always logs its counters,** also when it finds nothing. Otherwise
"found nothing" and "never ran" look the same in the log.

**A second pull doubles the data.** The local file is reused, but the job would
still write a second parquet. A `repair.sh` run for 2026-09-14 landed the trades
twice: 2,861,001 rows were read as 5,722,002. `--replace` and `--force-download`
are the two ways to write again on purpose.

**A dry run never waits and never reports "late".** On 2026-09-21 a dry run after
the cutoff turned the production check red.

**A 403 can mean three things:** bad keys, a dataset outside the plan, or a date
outside the history. The vendor returns 403, not 404, for 2013. The job lists
the bucket first; if that works, the keys are fine. Bad keys exit 3, so that
"a person must fix `.env`" is easy to see.

**A local copy is checked before S3 is asked.** Filtering a file that is already
on disk must not depend on the vendor. The copy is used only when its md5 matches
the manifest.

## What would change it

A publish time that the vendor guarantees, or an event when a file is ready.
