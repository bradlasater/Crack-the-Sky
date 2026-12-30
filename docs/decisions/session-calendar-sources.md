# Join two calendar files, and refuse to guess outside them

- **Status:** accepted
- **Date:** 2026-09-06
- **Code:** `pricing/calendar.py`, `ingest/common/market_gate.py`

## Decision

- Past dates come from `trading_days.json`, which the vendor's files prove.
- Future dates are weekdays that are not in `holidays.json`, from the day of its
  last download to its last entry.
- Any other date raises `CalendarRangeError`.
- Weekends are answered first, without either file.
- An early close is 13:00 ET.

## Why

**Neither file is enough.** The first ends at the last audit. The second knows
only what comes next.

**A wrong count is silent.** One session too many moves every vol and every theta
the same way, and all the numbers still look normal. So the module raises where
it would have to guess.

**The window starts on the day of the download, not at the first entry.** If the
first entry is in November, there is no earlier holiday only when the list was
downloaded before it. The vendor drops a holiday that has passed. `holidays_sync`
keeps the ones it already had, but only since 2027, so the past is incomplete. The
download date comes from the newest `raw/holidays/dt=` folder, and `prune_raw.sh`
keeps that data.

**A Saturday between the two jobs is normal.** `history_audit` runs on Saturday
and `holidays_sync` on Sunday. A weekday in the gap means that one of them is
late, and then a refusal is right.

**A broken key in the file is dropped.** It names no date, so nothing is lost. A
missing date stays missing, and asking for it raises.

**13:00 is fixed in the code.** Every early close that the vendor has sent ends
then.

## What would change it

An exchange calendar with past and future dates in one source.
