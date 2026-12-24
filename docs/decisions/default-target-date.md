# Jobs that read yesterday find it on the configured data root

- **Status:** accepted
- **Date:** 2026-12-10
- **Code:** `ingest/common/cli.py` (`with_default_date`),
  `ingest/common/config.py` (`default_data_root`)

## Decision

- Jobs that read the last session call `with_default_date` before `run_job`.
- A date given by the user always wins, as `--date X` or `--date=X`.
- "Yesterday" uses the calendar under `default_data_root()`.

## Why

**The date is needed before the settings are loaded.** `run_job` checks the
calendar with it. At that moment a `DATA_ROOT` that is only in `.env` is not in
the environment, so a plain call would read the holidays of `/data/massive`.
`default_data_root()` reads both places and does not ask for credentials.

**argparse keeps the last value.** A test for the word `--date` alone misses
`--date=X`. The default would then be added at the end and replace the user's
date without a message.

This affects runs by hand. The systemd units load `.env` themselves.

## What would change it

Loading the settings before the arguments are read.
