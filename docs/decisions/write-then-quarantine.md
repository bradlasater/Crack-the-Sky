# Write the new file first, then move the old one aside

- **Status:** accepted
- **Date:** 2026-09; one shared helper 2026-12-10
- **Code:** `ingest/common/landing.py` (`replace_clean`, `quarantine_prior`),
  `ingest/jobs/flatfile_pull.py`, `ingest/jobs/reconcile.py`

## Decision

1. List the files that this job wrote before.
2. Write the new file.
3. Only then move the listed files to `_quarantine/`.

Files are moved and never deleted. Append-only data (`decision_log`) refuses this
path.

## Why

**Each write adds a file.** Readers load every parquet file in a partition, so a
second run would return every row twice.

**The order protects the only copy.** If the old file moved first and the write
then failed, the partition would be empty. In a long refilter the usual cause is
a full disk, which is the worst time to lose the only copy.

**A file appears complete or not at all.** The writer uses a hidden temporary
name and then makes a hard link to the final name. `os.replace` would silently
overwrite a file that another writer created with the same name. `os.link` fails,
and the writer takes the next name.

**On a name collision the time stamp moves forward.** Two writes in the same
millisecond get the same name; back to back this happened about half the time.
Readers take the last part of the name as a number, so a `-2` at the end would
break them. Microseconds would break the gap checks against older files.

**`reconcile` and `flatfile_pull` write the same partition.** A refilter must
move the files of both jobs. Otherwise its new file sits next to the
`reconcile` copy, and every row counts twice.

**`{job}-*` also matches longer job names.** `dividends_sync` matches
`dividends_sync-SPY-…`, so the full name is checked before a file is moved.

## What would change it

A table format with atomic commits, such as Iceberg or Delta.
