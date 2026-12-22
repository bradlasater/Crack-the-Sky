"""grouped_daily: whole-market daily OHLCV in a single REST call.

``/v2/aggs/grouped/locale/us/market/stocks/{date}`` returns every US equity
and ETF for one session in one request (12,518 tickers on 2026-08-28), and it
is entitled on this tier. That makes it the cheapest independent record of
where SPY closed -- independent of the option chain, and independent of
``underlying_bars``, which reconstructs the day from minute aggregates.

Only ``TICKERS`` are kept by default; pass ``--underlying`` to widen, or
``--all`` to land the whole market (still a single API call).

Same-day equity aggregates are NOT entitled (403 "plan doesn't include this
data timeframe"), so this job targets the previous trading day.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from ingest.common import landing, ratelimit
from ingest.common.cli import run_job, with_default_date
from ingest.common.config import Settings
from ingest.common.http_client import MassiveClient
from ingest.common.logging_utils import JsonlLogger
from ingest.jobs import parse_underlyings, run_date_from_args, strip_flag

JOB = "grouped_daily"
DATASET = "underlying_day_bars"
GROUPED_PATH = "/v2/aggs/grouped/locale/us/market/stocks"
# One REST call returns the whole market, so widening this list is free.
# VIXY/UVXY/VXX are an independent sanity check on the VIX parity curve in
# clean/forwards -- they are ETF/ETN proxies, not the index, and will drift
# from it by roll cost; that drift is the signal, not an error.
TICKERS = ["SPY", "VIXY", "UVXY", "VXX"]


def _bar_record(bar: dict[str, Any]) -> dict[str, Any]:
    """Map one grouped-daily result to an underlying_day_bars record."""
    return {
        "ticker": bar.get("T"),
        "start_ms": bar.get("t"),
        "open": bar.get("o"),
        "high": bar.get("h"),
        "low": bar.get("l"),
        "close": bar.get("c"),
        "volume": bar.get("v"),
        "vwap": bar.get("vw"),
        "transactions": bar.get("n"),
    }


def _main_fn(
    args: argparse.Namespace, settings: Settings, logger: JsonlLogger, keep_all: bool
) -> dict[str, int]:
    run_date = run_date_from_args(args)
    client = MassiveClient(settings, priority=ratelimit.LOW)
    body = client.get(
        f"{GROUPED_PATH}/{run_date.isoformat()}", params={"adjusted": "true"}
    )
    results = body.get("results") or []

    wanted = set(parse_underlyings(args.underlying, TICKERS))
    matched = [
        _bar_record(b) for b in results
        if keep_all or str(b.get("T") or "") in wanted
    ]
    records = matched[: args.limit] if args.limit is not None else matched

    logger.log(
        "grouped_loaded",
        run_date=run_date.isoformat(),
        market_rows=len(results),
        kept=len(records),
        tickers=sorted(wanted) if not keep_all else "all",
    )
    if not matched and results:
        # The market traded (the response has rows) but none of the wanted
        # tickers are in it: the date, the ticker list, or the feed itself is
        # wrong. Fail loudly -- a green empty run is indistinguishable from a
        # holiday and hides the breakage.
        raise RuntimeError(
            f"grouped feed returned {len(results)} market rows for {run_date} "
            f"but none of the wanted tickers {sorted(wanted)} were among them"
        )
    if not records:
        # A genuinely empty response on a trading day means the date was
        # wrong or the market was closed; surface it rather than writing an
        # empty file. The market gate keeps real holidays out entirely.
        logger.log("grouped_empty", run_date=run_date.isoformat())
        return {"rows": 0}

    if not args.dry_run:
        raw_path = landing.write_raw(
            DATASET, run_date, records, job=JOB, data_root=settings.data_root
        )
        # Replace, do not add: after a Monday holiday Tuesday's T-1 is Friday
        # again, and a second file would double every bar. Raw keeps both.
        # Only a run with the timer's scope may replace. --underlying and
        # --limit cover less, so replacing would drop SPY's bar, and --all
        # is a hand backfill; those runs add a file as before.
        full_scope = not keep_all and args.underlying is None and args.limit is None
        write = landing.replace_clean if full_scope else landing.write_clean
        clean_path = write(
            DATASET, run_date, records, JOB, data_root=settings.data_root
        )
        logger.log("grouped_written", rows=len(records),
                   raw_path=str(raw_path), clean_path=str(clean_path))
    return {"rows": len(records)}


def main(argv: list[str] | None = None) -> None:
    """Entry point; defaults --date to the previous trading day."""
    argv, keep_all = strip_flag(list(sys.argv[1:] if argv is None else argv), "--all")
    argv = with_default_date(argv)

    def main_fn(
        a: argparse.Namespace, s: Settings, log: JsonlLogger
    ) -> dict[str, int]:
        return _main_fn(a, s, log, keep_all)

    run_job(JOB, main_fn, argv)


if __name__ == "__main__":
    main()
