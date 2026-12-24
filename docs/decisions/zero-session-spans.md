# Skip an expiry when no trading is left

- **Status:** accepted
- **Date:** 2026-09-06
- **Code:** `pricing/term_structure.py`, `pricing/surface.py`

## Decision

If vol time is zero, there is no row for that expiry. Do not set a minimum T.

## Why

With a session count, an expiry can be a day away and still have T = 0:

- 2025-01-09 was a day of mourning. From Wednesday to that Thursday there was no
  session.
- The last day before an AM settlement has no session left.

With no trading left there is no variance left, so no vol explains the price. A
minimum T would invent time that the calendar says does not exist.

## What would change it

A model with overnight variance, see
[settlement and half days](settlement-and-half-days.md).
