# Count sessions where the calendar can answer, and stamp every row

- **Status:** accepted
- **Date:** 2026-09-06
- **Code:** `pricing/daycount.py` (`HybridSessions`, `ROW_DAYCOUNTS`),
  `pricing/term_structure.py`, `pricing/surface.py`

## Decision

- Use sessions / 252 when the calendar covers the whole span. Past its last known
  holiday, use ACT/365.
- Every landed row stores which one was used, `bus/252` or `act/365`. It never
  stores "hybrid". A reader raises on a missing or unknown stamp.
- A hole inside the calendar is an error. It never falls back to ACT/365.

## Why

**Sessions alone would refuse the long expiries.** The vendor's holiday list ends
after some months. That affects 3.7% of `atm_term_structure` rows and 4.4% of
`vol_surface` rows, and none of the 5 to 45 day book. Pricing those rows on the
old convention is better than having no price.

**The stamp is needed because the answer can change.** The list grows every
Sunday. A span that falls back today may be counted in sessions in a later
rebuild. Without a stamp the two could not be told apart.

**A hole is not the same as the end of the list.** A missing weekday inside known
history, or between history and the holiday window, means that a sync job is
broken. It hits the short expiries, where one session matters most. Falling back
there would price the book on the wrong convention and look normal. A Saturday in
that gap is fine, because it needs no answer.

**A mixed batch is normal:** long expiries on one stamp, the rest on the other.

## What would change it

A holiday source that covers several years.
