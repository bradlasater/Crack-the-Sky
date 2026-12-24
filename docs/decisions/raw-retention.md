# Delete only raw data that we can get again

- **Status:** accepted
- **Date:** 2026-09
- **Code:** `scripts/prune_raw.sh`

## Decision

| Data | Kept | Rebuilt from |
|---|---|---|
| `raw/option_trades`, `raw/option_day_bars` | 90 days | flat files |
| `raw/option_minute_bars_ws` | 90 days | flat files |
| `raw/underlying_day_bars` | 90 days | one REST call |
| `_quarantine/**` | 30 days | already replaced in `clean/` |
| `raw/flatfiles` | always; 365 days with `--flatfiles` | S3 download |
| `clean/**`, `raw/option_snapshots`, `_meta/**`, reference data | always | cannot be rebuilt, or tiny |

- A partition is deleted only when `flatfile_manifest.json` shows that its flat
  file was read and kept rows.
  `raw/underlying_day_bars` has no flat file, so only its age counts.
- Without `--apply` the script only prints what it would delete.

## Why

**The manifest check** means that a failed pull can never delete the only copy.

**Flat files are off by default.** They are about 65 GB and are the vendor's own
record, against which everything else is compared. They can be downloaded again,
so the option exists for a full disk.

**Quarantine has its own clock.** It had grown to 22 GB. Its age is the time of
the run that moved the files, not the market date, so the script uses the file
time. It looks at each `dt=` folder and never at the folder above: that folder's
time does not change when new files land deeper inside, so 30 days of output
could be deleted at once.

**The settings are checked first.** A negative number of days would move the
limit into the future and delete everything.

## What would change it

A second copy of the raw data on another disk.
