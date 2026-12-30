"""holidays_sync: refresh the market-holiday cache.

Fetches ``/v1/marketstatus/upcoming`` and rewrites
``{DATA_ROOT}/_meta/holidays.json`` in the record shape consumed by
``ingest.common.market_gate`` (JSON array of ``{"date", "exchange", "name",
"status", "early_close"?}`` records). The raw response is also landed. A
response with no holidays fails the run and leaves the old file in place.

The vendor drops a holiday once it has passed, so records already on file for
past dates are kept. Without them the market gate would read last Friday's
holiday as a session from Sunday's sync onwards.

This job's timer fires on Sundays, so it always runs with ``--force`` injected:
the trading-day gate would otherwise skip every non-weekday run.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from ingest.common import landing, market_gate, ratelimit
from ingest.common.cli import run_job
from ingest.common.config import Settings
from ingest.common.http_client import MassiveClient
from ingest.common.logging_utils import JsonlLogger
from ingest.jobs import run_date_from_args

JOB = "holidays_sync"
MARKETSTATUS_UPCOMING_PATH = "/v1/marketstatus/upcoming"

# Keys forwarded verbatim from the API record into the holidays cache.
_KEPT_KEYS = ("date", "exchange", "name", "status", "early_close", "open", "close")


def _holiday_record(result: dict[str, Any]) -> dict[str, Any]:
    """Normalize one marketstatus record to the market_gate holidays shape."""
    return {k: result[k] for k in _KEPT_KEYS if k in result}


def _past_records(meta: Path, today: date) -> list[dict[str, Any]]:
    """Records already on file for dates before ``today``.

    Only the past is kept: for today onwards the vendor's new answer is the
    truth, so a closure it has withdrawn must not survive here. A missing or
    unreadable file has no past to keep, and the sync then repairs it.
    """
    try:
        old = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(old, list):
        return []
    return [
        r for r in old
        if isinstance(r, dict) and r.get("date") and str(r["date"]) < today.isoformat()
    ]


def _main_fn(
    args: argparse.Namespace, settings: Settings, logger: JsonlLogger
) -> dict[str, int]:
    run_date = run_date_from_args(args)
    client = MassiveClient(settings, priority=ratelimit.LOW)
    body = client.get(MARKETSTATUS_UPCOMING_PATH)
    raw_results = body if isinstance(body, list) else body.get("results") or []
    records = [
        _holiday_record(r) for r in raw_results if isinstance(r, dict) and r.get("date")
    ]
    raw_path = None
    if not args.dry_run:
        # Land the answer before the check below. Raw is the archive, and
        # after an empty or odd answer it is what tells a vendor fault from
        # a parsing fault. With no results, land the whole body instead.
        raw_path = landing.write_raw("holidays", run_date, raw_results or [body],
                                     job=JOB, data_root=settings.data_root)
    if not records:
        # The exchanges always publish upcoming holidays, so an empty answer
        # is a vendor or parsing fault. Writing it would wipe the calendar
        # that every job's market gate reads, and all jobs would then run on
        # the next holiday. Fail the run and keep the old file.
        raise RuntimeError(
            f"{MARKETSTATUS_UPCOMING_PATH} returned no holidays "
            f"({len(raw_results)} raw results); keeping the old holidays.json"
        )
    if not args.dry_run:
        meta = landing.meta_path("holidays.json", settings.data_root)
        # The real clock, not --date: the answer is always about today onwards.
        kept = _past_records(meta, market_gate.today_et())
        kept = [r for r in kept if r not in records]
        # Atomic, like rates_sync's cursor: every job's market gate reads this
        # file, so a crash mid-write must not leave it truncated.
        tmp = meta.with_suffix(".tmp")
        tmp.write_text(json.dumps(kept + records, indent=2) + "\n", encoding="utf-8")
        tmp.replace(meta)
        logger.log(
            "holidays_synced",
            rows=len(records),
            kept_past=len(kept),
            raw_path=str(raw_path),
            meta_path=str(meta),
        )
    return {"rows": len(records)}


def main(argv: list[str] | None = None) -> None:
    """Entry point: ``python -m ingest.jobs.holidays_sync``.

    Forces the run past the trading-day gate (the job is scheduled on
    Sundays purely to refresh the calendar cache).
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--force" not in argv:
        argv.append("--force")
    run_job(JOB, _main_fn, argv)


if __name__ == "__main__":
    main()
