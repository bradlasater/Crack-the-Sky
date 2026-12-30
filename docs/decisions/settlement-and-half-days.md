# An option ends at its settlement time, not at the end of a date

- **Status:** accepted; half days on the live path are open, see the
  [backlog](../backlog.md)
- **Date:** 2026-09; AM rule for vol time 2026-12-10; half-day canary 2026-12-23
- **Code:** `marketdata/opra.py` (`SETTLEMENT_ET`), `pricing/from_market.py`,
  `pricing/daycount.py`, `pricing/drift_check.py`

## Decision

- SPY and SPXW settle at 16:00 ET. SPX monthlies, VIX and VIXW settle at 09:30 ET.
- Vol time for an AM root stops at the open. A session count leaves out the
  expiry day; ACT/365 leaves out the 6.5 hours from 09:30 to 16:00.
- On a half day the close moves to 13:00 and the open does not.
- `expiry_instant` moves the close only when the caller passes a calendar.

## Why

**A date is not a time.** Midnight UTC on the expiry date is 20:00 ET the day
before. That makes T about 20 hours short for a PM root. The implied vol was
wrong by about 1.08 points at 7 days and 0.15 points at 30 days, and every
option that expired the same day looked expired already.

**VIX settles at the Wednesday open,** in both its series. Using 16:00 would make
T 6.5 hours too long.

**The AM rule is a simplification.** The night before an AM expiry still moves
the settlement price, but a session count has no unit smaller than one session.
So T is a little short, and on the last day it is zero and the row is skipped.
Adding a part of a session would need an estimate that we do not have.

**The stamp does not show the settlement side.** The `underlying` column already
fixes it, so `(daycount, underlying)` says how T was counted. A new stamp value
would break every reader.

**An early close cannot move an AM settlement,** so those roots never ask the
calendar. For a PM root outside the calendar window the error goes to the caller.
Past half days are not stored in the calendar files, and 16:00 would be a guess.

**The canary on a half day.** With a fixed 16:40 as-of, every print on 2026-11-27
was hours old, and the run failed with "no contracts priced". Now the as-of is 40
minutes after the real close (13:40), and contracts that expire that day count as
expired. `holidays.json` has no dates from before 2027, so a run for an older half day
needs `--cutoff-et 13:40`.

## What would change it

Step 4 of the [calendar plan](../plans/trading-day-calendar.md): the live path
passes a calendar.
