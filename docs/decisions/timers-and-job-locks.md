# systemd timers from one schedule file, and one lock for each job

- **Status:** accepted
- **Date:** 2026-09-10; locks moved out of `/tmp` 2026-12-10
- **Code:** `deploy/schedule.json`, `deploy/ansible/templates/`,
  `scripts/cronjob.sh`, `tests/test_schedule.py`

## Decision

- `deploy/schedule.json` is the only schedule. The timers and the Healthchecks
  checks are both made from it. Times are New York time.
- Each entry has the schedule twice, as `cron` and as `on_calendar`. A test
  checks that both fire at the same moments. Nothing installs the cron form.
- Every job runs through `scripts/cronjob.sh`, which takes a lock for the job
  name. If the lock is taken, the run is skipped and `job_skipped` is logged.
- The lock files are in a folder that only this user can write.
- Two units with the same job name (`--expired`, `--eod`) share one lock and one
  check, so the second one has no `healthchecks` block.

## Why

**Two forms, because one is hard to read.** `Mon-Fri 10..15:00..59:00` is easy to
get wrong. `* 10-15 * * 1-5` is not, so it is the control.

**A skipped run must be visible.** `flock -n` ends without a message. On
2026-09-02, six `trades_watchlist` runs were dropped that way, and only a
comparison of the log with the schedule showed it. A job with no time to spare is
the thing to see before it stops.

**The lock is taken before the command runs.** An earlier version wrapped the
command in `flock -E 99`, so a command that really ended with 99 looked like a
skipped run and returned 0.

**A skip sends no ping.** The run that holds the lock will send it.

**Not in `/tmp`.** Another user on the machine could create a file with that name
first and block every run. The folder is `$XDG_RUNTIME_DIR/locks`, only if this
user owns it, because `su` keeps the value of the previous user. Then
`/run/user/<uid>`, then the cache folder. A change of this path means that a run
by hand and a timer run could overlap, so deploy it between sessions.

**`.env` is also read by the wrapper,** for runs by hand. It fills only variables
that are not set. An empty value counts as set, so a test cannot send a real ping.

**`rates_sync` runs Monday to Friday.** It is not about the day before: it takes
the newest curve and stores it under today's date. On Saturday the market gate
stopped it, and without a Monday run everything used a curve three trading days
old.

**JSON and not YAML,** because Ansible and plain Python can both read it.

**The old crontab was removed on 2026-09-10.** If it came back, every job would
start twice, and the locks would hide it. The `box` workflow checks for it, and
also that the installed units match a new render.

## What would change it

A second machine. The locks work only on one.
