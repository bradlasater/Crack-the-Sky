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

The records are added area by area.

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
