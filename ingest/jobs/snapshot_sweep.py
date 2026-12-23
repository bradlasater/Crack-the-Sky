"""snapshot_sweep: full-chain option snapshots per underlying.

Paginates ``/v3/snapshot/options/{underlying}`` (limit=250) for SPY and
I:SPX, landing clean ``option_snapshots`` parquet (nested payload flattened
via ``schemas.flatten_snapshot``) plus a ``forwards`` record set derived from
put-call parity on the chain.

**This is the only dataset here that cannot be backfilled.** Trades and bars
can be re-pulled from S3 flat files years later; implied volatility, greeks,
open interest and the underlying price exist only at the moment they are
swept. That is why this job runs at the highest cadence and why the other
REST jobs yield API budget to it.

Chains are swept concurrently: SPY (~55 pages, ~7s), I:SPX (~115 pages, ~13s)
and VIX (~7 pages, ~1s) are independent, so wall time is the slowest chain
rather than the sum, which is what makes a 1-minute schedule fit. VIX is
almost free next to the other two. Pagination *within* a chain
stays sequential because ``next_url`` is a chain.

Being independent, they also fail independently: one chain's error is
recorded and the rest still land, and the run fails only when *every* chain
does. Each chain writes its own parquet, so letting a single failure out
would both discard the chains that already succeeded and have ``run_job``
retry the whole sweep -- re-fetching them into a second file for the same
minute.

Raw JSONL is off by default (``--raw`` re-enables it): at a 1-minute cadence
it is ~6 GB/day of payload whose every schema-projected field is already in
the parquet.
"""

from __future__ import annotations

import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from itertools import islice

from ingest import schemas
from ingest.common import landing
from ingest.common.cli import healthcheck_url, ping, run_job
from ingest.common.config import Settings
from ingest.common.http_client import MassiveClient
from ingest.common.logging_utils import JsonlLogger
from ingest.common.rates import RateCurveError, load_curve
from ingest.jobs import (
    forward_from_parity,
    keep_ticker,
    parse_underlyings,
    run_date_from_args,
    strip_flag,
)

JOB = "snapshot_sweep"
DEFAULT_UNDERLYINGS = ["SPY", "I:SPX", "VIX"]
SNAPSHOT_PATH = "/v3/snapshot/options"

# Slug for the second check, pinged only when every chain came back clean.
# The job's own check cannot carry this: a partial failure has to report
# success (see _main_fn), so a chain that is down on every single run keeps
# massive-snapshot-sweep green forever. Pinging a separate check only on a
# fully clean sweep turns Healthchecks' grace period into the alert -- one
# transient failure is absorbed by the next minute's clean run, and a chain
# down for longer than the grace stops the pings and pages.
ALL_CHAINS_JOB = "snapshot_sweep_all_chains"


def _sweep_underlying(
    settings: Settings,
    logger: JsonlLogger,
    args,
    underlying: str,
    eod: bool,
    write_raw: bool,
    log_lock: threading.Lock,
) -> dict[str, int]:
    """Snapshot the full chain of one underlying; returns pages/rows.

    Gets its own ``MassiveClient`` (the shared token bucket still bounds the
    request rate of every job on the box) so page counting stays per-chain
    when chains run concurrently.
    """
    run_date = run_date_from_args(args)
    client = MassiveClient(settings)
    pages = 0
    orig_get = client.get

    def counting_get(path, params=None):  # one GET per snapshot page
        nonlocal pages
        pages += 1
        return orig_get(path, params=params)

    client.get = counting_get  # type: ignore[method-assign]
    try:
        stream = client.paginate(
            f"{SNAPSHOT_PATH}/{underlying}", params={"limit": 250}, limit=250
        )
        if args.limit is not None:
            stream = islice(stream, args.limit)
        raw_results = list(stream)
    finally:
        client.get = orig_get  # type: ignore[method-assign]

    # The vendor lists every root it files under an underlying in that
    # underlying's chain: since 2026-11-09 that includes SPXO under I:SPX and
    # B1SPY under SPY. Only OPTION_ROOTS belong in the clean dataset (and in
    # the parity forwards, which would otherwise mix a second series into the
    # same strikes). Raw keeps the vendor's full response.
    records = []
    foreign: dict[str, int] = {}
    for rec in (schemas.flatten_snapshot(r) for r in raw_results):
        if keep_ticker(rec.get("ticker") or ""):
            records.append(rec)
        else:
            root = str(rec.get("ticker") or "")[2:6] or "?"
            foreign[root] = foreign.get(root, 0) + 1
    if foreign:
        with log_lock:
            logger.log("foreign_roots_dropped", underlying=underlying,
                       rows=sum(foreign.values()), by_prefix=foreign)

    # Parity gives C - P = e^{-rT}(F - K), so the spread must be undiscounted
    # to get the forward. Without a curve the r=0 approximation is used and
    # the rows say so via method="parity-r0" -- the sweep must never fail
    # because the rates warehouse is behind.
    rate_fn = None
    try:
        curve = load_curve(run_date, data_root=settings.data_root)
        rate_fn = lambda _expiry: curve.at(max((_expiry - run_date).days, 1) / 365.0)  # noqa: E731
    except RateCurveError as exc:
        with log_lock:
            logger.log("forward_rate_unavailable", underlying=underlying, reason=str(exc))
    forwards = forward_from_parity(records, rate_for_expiry=rate_fn, asof_date=run_date)
    label = f"{JOB}-eod" if eod else JOB

    if args.dry_run:
        with log_lock:
            logger.log(
                "snapshot_swept", underlying=underlying, eod=eod, pages=pages,
                rows=len(records), forwards=len(forwards), dry_run=True,
            )
        return {"rows": len(records), "pages": pages, "forwards": len(forwards)}

    raw_path = None
    if write_raw:
        raw_path = landing.write_raw(
            "option_snapshots", run_date, raw_results,
            job=f"{label}-{underlying}", data_root=settings.data_root,
        )
    clean_path = landing.write_clean(
        "option_snapshots", run_date, records,
        job=f"{label}-{underlying}", data_root=settings.data_root,
    )
    forwards_path = None
    if forwards:
        forwards_path = landing.write_clean(
            "forwards", run_date, forwards,
            job=f"{label}-{underlying}", data_root=settings.data_root,
        )

    with log_lock:
        logger.log(
            "snapshot_swept",
            underlying=underlying,
            eod=eod,
            pages=pages,
            rows=len(records),
            forwards=len(forwards),
            atm_forward=round(forwards[0]["forward"], 4) if forwards else None,
            raw_path=str(raw_path) if raw_path else None,
            clean_path=str(clean_path),
            forwards_path=str(forwards_path) if forwards_path else None,
        )
    return {"rows": len(records), "pages": pages, "forwards": len(forwards)}


def _main_fn(args, settings: Settings, logger: JsonlLogger, eod: bool, write_raw: bool):
    underlyings = parse_underlyings(args.underlying, DEFAULT_UNDERLYINGS)
    log_lock = threading.Lock()
    totals = {"rows": 0, "pages": 0, "forwards": 0, "eod": eod}
    # The exception objects are kept, not just their text: run_job classifies
    # retryability by exception *type*, so the all-failed path below has to
    # re-raise the real thing.
    failures: list[tuple[str, Exception]] = []

    def sweep(underlying: str) -> dict[str, int] | None:
        try:
            return _sweep_underlying(
                settings, logger, args, underlying, eod, write_raw, log_lock
            )
        except Exception as exc:  # noqa: BLE001 - one bad chain must not kill the run
            with log_lock:
                failures.append((underlying, exc))
            return None

    with ThreadPoolExecutor(
        max_workers=max(1, len(underlyings)), thread_name_prefix=JOB
    ) as pool:
        for counters in pool.map(sweep, underlyings):
            if counters is None:
                continue
            totals["rows"] += counters["rows"]
            totals["pages"] += counters["pages"]
            totals["forwards"] += counters["forwards"]

    for underlying, exc in failures:
        logger.log(
            "chain_error", underlying=underlying, error=f"{type(exc).__name__}: {exc}"
        )

    # Letting one chain's exception out of this function costs the run twice
    # over. Each chain writes its own parquet inside _sweep_underlying, so the
    # chains that finished are already on disk -- and run_job retries the whole
    # sweep on a transient error, which re-fetches them and lands a *second*
    # file for the same minute. Duplicate snapshot rows are not repairable
    # after the fact the way a missed page is, because this dataset cannot be
    # re-pulled at all.
    #
    # Every chain failing is the different case: an outage (lost entitlement,
    # broken endpoint) that must not report success, and one with nothing
    # landed for the retry to duplicate.
    if underlyings and len(failures) == len(underlyings):
        logger.log(
            "sweep_failed",
            chains=len(underlyings),
            failed=[underlying for underlying, _ in failures],
        )
        # Re-raise the first chain's own exception rather than a summarising
        # wrapper. cli._is_retryable classifies by exception *type* and does
        # not look through __cause__, so a RuntimeError around an exhausted
        # 429/5xx would mark a transient whole-endpoint outage deterministic
        # and spend one attempt where this used to get three. The summary is
        # in sweep_failed above, which is the part a human reads anyway; the
        # exception's job here is to carry the retry classification.
        #
        # Retrying is safe precisely here: every chain failed, so nothing
        # landed for the retry to duplicate.
        raise failures[0][1]

    totals["errors"] = len(failures)

    # Alert on *sustained* partial capture, not on a single bad chain. At a
    # 1-minute cadence, pinging /fail on any failure would page on every
    # transient 429; withholding this ping instead lets the check's grace
    # window decide how long a chain may stay down before it matters.
    #
    # Skipped on a dry run, which lands nothing and so cannot attest that the
    # capture is healthy.
    if underlyings and not failures and not args.dry_run:
        url, autocreate = healthcheck_url(settings, ALL_CHAINS_JOB)
        ping(
            url, "", autocreate,
            body=f"{len(underlyings)} chains clean: {totals['rows']} rows",
        )

    return totals


def main(argv: list[str] | None = None) -> None:
    """Entry point: ``python -m ingest.jobs.snapshot_sweep [--eod] [--raw]``."""
    argv, eod = strip_flag(list(sys.argv[1:] if argv is None else argv), "--eod")
    argv, write_raw = strip_flag(argv, "--raw")

    def main_fn(a, s, log):
        return _main_fn(a, s, log, eod, write_raw)

    run_job(JOB, main_fn, argv)


if __name__ == "__main__":
    main()
