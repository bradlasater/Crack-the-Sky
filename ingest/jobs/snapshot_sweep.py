"""snapshot_sweep: full-chain option snapshots per underlying.

Paginates ``/v3/snapshot/options/{underlying}`` (limit=250) for SPY, I:SPX
and VIX, landing clean ``option_snapshots`` parquet (nested payload flattened
via ``schemas.flatten_snapshot``) plus a ``forwards`` record set derived from
put-call parity on the chain. ``--raw`` also keeps the raw JSONL.

**This is the only dataset here that cannot be backfilled**, so the other REST
jobs yield API budget to it. Chains are swept concurrently and fail
independently: the run fails only when *every* chain does.
See docs/decisions/snapshots-irreplaceable.md.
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

# Second check, pinged only when every chain came back clean: a partial failure
# reports success, so the job's own check cannot show a chain that stays down.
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

    # The vendor files other roots under ours (SPXO under I:SPX, B1SPY under
    # SPY, since 2026-11-09). Only OPTION_ROOTS belong in the clean dataset and
    # in the parity forwards. Raw keeps the vendor's full response.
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

    # Without a curve, use r=0 and record method="parity-r0": the sweep must
    # never fail because the rates warehouse is behind.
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
    # Keep the exception objects: run_job decides on a retry by exception *type*.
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

    # Never let one chain's exception out: run_job would retry the whole sweep
    # and land a second file for the chains that already finished. When every
    # chain failed, nothing landed, so a retry is safe.
    # See docs/decisions/snapshots-irreplaceable.md.
    if underlyings and len(failures) == len(underlyings):
        logger.log(
            "sweep_failed",
            chains=len(underlyings),
            failed=[underlying for underlying, _ in failures],
        )
        # Re-raise the original exception, never a wrapper: cli._is_retryable
        # reads the type and does not look through __cause__.
        raise failures[0][1]

    totals["errors"] = len(failures)

    # Alert on a chain that stays down, not on one bad sweep: withhold this
    # ping and let the check's grace window decide. A dry run lands nothing,
    # so it cannot attest anything.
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
