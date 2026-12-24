# One Healthchecks check for each job, and an end for every start

- **Status:** accepted
- **Date:** 2026-09
- **Code:** `ingest/common/cli.py`, `ingest/common/config.py`,
  `scripts/setup_healthchecks.py`, `scripts/cronjob.sh`

## Decision

- Each job pings its own check, `massive-<job>`, created on the first ping.
- Every run sends `/start` and then exactly one final ping, on every way out.
- The old setting `HEALTHCHECKS_PING_URL` stops the job with a message that says
  how to change it.
- A job that owns extra checks also settles them on a holiday.

## Why

**One shared check hides dead jobs.** It turns green when any job succeeds. The
failure that really happens here is a job that stops running, and a shared check
can never show it.

**`/start` shows a run that hangs.** But a start without an end is reported as a
hung run. The timers fire on every weekday, so without a ping on the holiday path
there would be about ten false pages a year. People then stop reading pages.

**Extra checks are not pinged after a normal run.** `snapshot_sweep` holds back
its second ping when a chain failed, and only that job knows it.

**Keep the key out of the logs.** The ping URL contains the key, and the box
workflow writes to a public log. A failed ping prints only the error type and the
host.

**The message is cut to size in bytes, not characters.** The limit is 10 KB.

**The two websocket checks.** `ws_minute_bars` starts at 09:25 and sends its last
ping at about 16:35. Its grace is 480 minutes, so a missing end shows at 17:25;
with 600 it was 19:25. That check cannot show a process that dies during the day.
A second check, `ws_minute_bars_alive`, gets a ping every 5 minutes. One cron
line cannot say "from 09:30 to 16:35", so it covers only hours that are fully
inside the capture. A stop between 10:00 and 15:55 shows in about 10 minutes, one
in the first 35 minutes at 10:10, and a later one at 17:25. On holidays and half
days the job stays up and keeps sending this ping until 15:57.

## What would change it

Another monitoring service. Keep one check per job and the "no silent stop" rule.
