# The websocket capture: explicit tickers, a late end, and a liveness check

- **Status:** accepted
- **Date:** 2026-09; restart and holiday pings 2026-12-10; boot catch-up 2026-12-22
- **Code:** `ingest/jobs/ws_minute_bars.py`, `ingest/jobs/ws_boot_catchup.py`,
  `ingest/common/market_gate.py`

## Decision

- Subscribe to every contract by name, in chunks, on one connection.
- Capture until 35 minutes after the close (16:35 ET on a normal day).
- Ping a second check, `ws_minute_bars_alive`, every five minutes.
- Zero rows, or any record lost by the writer, is a failed run.

## Why

**Explicit tickers.** The wildcard `AM.O:SPY*` is accepted on this plan but
delivers no events. A named ticker delivers bars. So the job needs the latest
`contracts` partition before it can start.

**The end is worked out, not picked:**

| Minutes | Reason |
|---|---|
| +15 | options trade until 16:15, after the 16:00 stock close |
| +15 | the feed is delayed by 15 minutes |
| +1 | a bar is sent only after its minute ends |
| +4 | margin for late delivery |

**A quiet feed is not an error.** After the server confirms the subscription,
silence is only logged. Before that, 90 seconds of silence restarts the
connection.

**The liveness check.** The job pings at 09:25 and at the end, so a capture that
dies at 09:26 would look fine until the evening. The second check finds it in
about ten minutes. It expects a ping every five minutes from 10:00 to 15:55 on
every weekday. So on a holiday, and after an early close, the job stays up and
keeps pinging. One ping at 09:25 would cover only until about 10:10. The minutes
outside that window are left to the main check, because one cron line cannot
describe 09:30 to 16:35.

**A restart must not hide a failure.** systemd starts the job again 10 seconds
after a failed exit. At the end of the day that run finds the window closed. It
used to ping success and clear the page. Now it pings success only when the last
run logged for that date ended well.

**Every way out sends a final ping.** A `/start` without an end makes
Healthchecks report a hung run hours later.

**The boot catch-up decides first, then starts the normal unit.** The timer
fires once a day and does not catch up. On 2026-12-22 the box restarted at 14:15
and the capture stayed down until the next morning. Starting the capture on
every boot would be wrong: at night it would ping `/start` and then sleep until
09:25, and on a weekend it would clear a real failure from Friday.

**A saved line is not a raw frame.** The writer drops the `ev` field, so saved
lines need their own parser, `parse_persisted_line`. `reconcile` once used
`parse_events` and reported zero websocket rows on days when capture worked.

## Evidence

On 2026-09-01 to 09-03, bars arrived 962.7 seconds after their minute started:
the 15 minute delay plus the 60 second bar. With the old end (close + 20) the
last bar started at 16:03. On 2026-09-02 that lost 6,927 rows, 63% of the
difference that `reconcile` reported that day. The flat files carry the same
bars, so no data was lost.

## What would change it

A real-time feed (no 15 minute delay), or a plan where the wildcard works.
