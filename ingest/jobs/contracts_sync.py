"""contracts_sync: sync the option-contract reference universe per underlying.

Paginates ``/v3/reference/options/contracts`` for each underlying (default
SPY, SPX and VIX; the SPXW endpoint returns 0 rows because SPXW weeklies are
listed under SPX, but SPXW stays accepted when passed explicitly), lands raw
JSONL plus a clean ``contracts`` parquet partition, and diffs the new contract
set against the previous clean partition for the same underlying, logging
``{event: "contracts_diff", new: n, gone: n}``.

``--expired`` adds an ``expired=true`` pass written to the separate
``contracts_expired`` dataset (same schema), and injects ``--force`` --
see :func:`main` for why that is not optional.
"""

from __future__ import annotations

import sys
from itertools import islice
from typing import Any

from ingest import schemas
from ingest.common import landing, market_gate, ratelimit
from ingest.common.cli import run_job
from ingest.common.config import Settings
from ingest.common.http_client import MassiveClient
from ingest.common.logging_utils import JsonlLogger
from ingest.jobs import (
    _latest_files_by_underlying,
    latest_clean_records,
    parse_underlyings,
    partition_dates,
    run_date_from_args,
    strip_flag,
    underlying_root,
)

JOB = "contracts_sync"
# SPXW is deliberately NOT in the default: its endpoint returns 0 rows
# (verified live) because SPXW weeklies are listed under the SPX underlying.
DEFAULT_UNDERLYINGS = ["SPY", "SPX", "VIX"]
CONTRACTS_PATH = "/v3/reference/options/contracts"


def _previous_tickers(
    settings: Settings, dataset: str, run_date, underlying: str
) -> set[str]:
    """Tickers of the most recent partition that actually holds ``underlying``.

    Do not use the newest partition: the underlyings are synced in order into a
    *shared* one, so it may not contain this underlying yet, and every contract
    would look new. See docs/decisions/contracts-diff-baseline.md.
    """
    for dt in reversed(partition_dates(settings, dataset)):
        if dt > run_date:
            continue
        # Answer from the filenames before touching parquet: a partition with
        # no file labelled with this underlying cannot hold a baseline for it.
        # Files with no underlying label (``other``) still have to be read.
        files, other = _latest_files_by_underlying(settings, dataset, dt)
        if underlying_root(underlying) not in files and not other:
            continue
        tickers = {
            r["ticker"]
            for r in latest_clean_records(settings, dataset, dt)
            if r.get("underlying_ticker") == underlying and r.get("ticker")
        }
        if tickers:
            return tickers
    return set()


def _sync_pass(
    client: MassiveClient,
    settings: Settings,
    logger: JsonlLogger,
    args,
    underlying: str,
    dataset: str,
    expired: bool,
) -> dict[str, int]:
    """Fetch, land and diff contracts for one underlying; returns counters."""
    run_date = run_date_from_args(args)
    params: dict[str, Any] = {
        "underlying_ticker": underlying,
        "order": "asc",
        "sort": "ticker",
    }
    if expired:
        params["expired"] = "true"
    stream = client.paginate(CONTRACTS_PATH, params=params, limit=1000)
    if args.limit is not None:
        stream = islice(stream, args.limit)
    raw_results = list(stream)
    records = [schemas.contract_record(r) for r in raw_results]

    previous = _previous_tickers(settings, dataset, run_date, underlying)
    current = {r["ticker"] for r in records if r.get("ticker")}
    diff = {"new": len(current - previous), "gone": len(previous - current)}

    if not args.dry_run:
        raw_path = landing.write_raw(
            dataset, run_date, raw_results, job=f"{JOB}-{underlying}"
        )
        clean_path = landing.write_clean(
            dataset, run_date, records, job=f"{JOB}-{underlying}"
        )
        logger.log(
            "contracts_synced",
            underlying=underlying,
            dataset=dataset,
            rows=len(records),
            raw_path=str(raw_path),
            clean_path=str(clean_path),
        )
    logger.log("contracts_diff", underlying=underlying, dataset=dataset, **diff)
    return {"rows": len(records), **diff}


def _main_fn(args, settings: Settings, logger: JsonlLogger, expired: bool, user_forced: bool):
    client = MassiveClient(settings, priority=ratelimit.LOW)
    underlyings = parse_underlyings(args.underlying, DEFAULT_UNDERLYINGS)
    totals = {"rows": 0, "new": 0, "gone": 0, "expired_rows": 0}
    # The live-universe pass belongs to sessions only, so it re-checks the
    # calendar itself. The --force that --expired injects (see main) must not
    # reach it; only a force the *caller* typed overrides the calendar here.
    run_date = run_date_from_args(args)
    sync_live = user_forced or market_gate.is_trading_day(run_date, settings.data_root)
    if not sync_live:
        logger.log("contracts_live_pass_skipped", date=run_date.isoformat(),
                   reason="not a trading day; expired pass only")
    for underlying in underlyings:
        if sync_live:
            counters = _sync_pass(client, settings, logger, args, underlying, "contracts", False)
            totals["rows"] += counters["rows"]
            totals["new"] += counters["new"]
            totals["gone"] += counters["gone"]
        if expired:
            counters = _sync_pass(
                client, settings, logger, args, underlying, "contracts_expired", True
            )
            totals["expired_rows"] += counters["rows"]
    return totals


def main(argv: list[str] | None = None) -> None:
    """Entry point: ``python -m ingest.jobs.contracts_sync [--expired]``.

    ``--expired`` injects ``--force``: it is scheduled on Saturdays, so the
    market gate would stop it before any work, and that quiet exit counts as a
    success. The plain weekday runs stay gated on purpose, because they must
    not write a contracts partition on a holiday.
    See docs/decisions/contracts-diff-baseline.md.
    """
    argv, expired = strip_flag(list(sys.argv[1:] if argv is None else argv), "--expired")
    user_forced = "--force" in argv
    if expired and not user_forced:
        argv.append("--force")

    def main_fn(a, s, log):
        return _main_fn(a, s, log, expired, user_forced)

    run_job(JOB, main_fn, argv)


if __name__ == "__main__":
    main()
