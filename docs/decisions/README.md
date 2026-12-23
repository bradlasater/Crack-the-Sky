# Decision records

One file per decision: what we chose, why, and what would change it. The code
keeps a short rule and a path to the record, for example:

```python
# Write first, then quarantine. Never reorder.
# See docs/decisions/write-then-quarantine.md
```

**What stays in the code:** API docstrings, units, sign rules, and warnings such
as "do not reorder". A reader must be able to use the code safely without
opening a record.

**What goes in a record:** the reasons, the measurements, the incidents, and the
options we rejected.

## Index

### Capture

- [Option snapshots come first, because they cannot be pulled again](snapshots-irreplaceable.md)
- [The websocket capture: explicit tickers, a late end, and a liveness check](websocket-capture-window.md)
- [Poll quiet contracts less often](trades-adaptive-polling.md)
- [One rate limit for the whole box, with priority for the sweep](shared-rate-limit.md)
- [Each underlying gets its own reference price, from put-call parity](parity-reference-price.md)

### Flat files and storage

- [Late flat files: fail the run, then repair the last ten sessions](flatfile-late-publish.md)
- [Three layers of retry, each for a different kind of failure](retry-layers.md)
- [Write the new file first, then move the old one aside](write-then-quarantine.md)
- [Option trades have two sources, and a reader must choose one](trades-two-sources.md)
- [The vendor's own files say which past days were sessions](session-oracle.md)
- [Nanosecond timestamps never pass through a float](exact-integer-timestamps.md)

### Reference data

- [Match the whole OPRA root, and read every year as 20xx](opra-roots-and-years.md)
- [Compare each underlying's contracts with its own last list](contracts-diff-baseline.md)
- [Discount with the Treasury curve, and fail when there is none](treasury-curve-no-default-rate.md)
- [Jobs that read yesterday find it on the configured data root](default-target-date.md)

### Operations

- [One Healthchecks check for each job, and an end for every start](healthchecks-per-job.md)

## How to add one

1. Copy the template to `docs/decisions/<slug>.md`. Name it after the topic, not
   after a date or a ticket.
2. Add it to the index above. `tests/test_docs_drift.py` checks that every
   record is in the index and that every path named in the code exists.
3. If a decision changes, edit its record and say what changed. Do not add a
   second record for the same topic.

```markdown
# Title: the decision in a few words

- **Status:** accepted | open | replaced
- **Date:** when it was decided
- **Code:** the files that follow it

## Decision

## Why

## Evidence

## What would change it
```
