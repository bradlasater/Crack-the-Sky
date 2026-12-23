"""ATM implied-vol term structure, one row per (date, root, expiry).

Reduces ``option_day_bars`` to the level and slope of the ATM curve. The bars
go back to 2022-08-31 (``option_snapshots`` does not) but carry no contract
terms, so those come out of the OPRA symbol via
:func:`ingest.jobs.parse_option_ticker`.

**The forward is recovered from parity, not from a spot**, with
``forward_from_parity``. For VIX this is the VX future of that expiry, which is
the correct object for a term structure. Pricing is done in the forward
measure -- ``S = F`` with ``q`` implied from ``F``, which is Black-76.

**ATM is the strike nearest the forward**, with both legs inverted and
averaged. Both legs are written out, but agreement is no evidence when that
strike is also the one parity chose: the legs then agree by construction.
See docs/decisions/day-bar-reductions.md.

Run: ``python -m pricing.term_structure [--date YYYY-MM-DD] [--underlying SPXW,VIX]``
(default date: the previous trading day). For the archive, use
``scripts/build_term_structure.py``.
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

from ingest.common import landing
from ingest.common.cli import run_job, with_default_date
from ingest.common.config import Settings
from ingest.common.logging_utils import JsonlLogger
from ingest.common.rates import load_curve, rate_for
from ingest.jobs import (
    OPTION_ROOTS,
    forward_from_parity,
    parse_option_ticker,
    parse_underlyings,
)
from pricing.daycount import (
    DEFAULT_DAYCOUNT,
    DayCount,
    discount_year_fraction,
    hybrid_for,
    is_am_settled,
)
from pricing.iv import implied_vol

JOB = "term_structure"
DATASET = "atm_term_structure"
SRC = "day_bars"

# No DAYS_PER_YEAR here, deliberately: vol time and money time must not share a
# denominator. See docs/decisions/vol-time-and-money-time.md.


def bars_to_chain(rows: list[dict[str, Any]], root: str) -> list[dict[str, Any]]:
    """Day-bar rows -> snapshot-shaped records for ``forward_from_parity``.

    Only the four fields parity reads are populated. Every consumer of
    ``option_day_bars`` must recover the forward through here, or the curve,
    the surface and the drift canary would disagree on F for the same day.
    """
    out = []
    for row in rows:
        terms = parse_option_ticker(row.get("ticker"))
        if terms is None or terms["root"] != root:
            continue
        close = row.get("close")
        if close is None or float(close) <= 0:
            continue
        out.append({
            "details_expiration_date": terms["expiration_date"],
            "details_strike_price": terms["strike"],
            "details_contract_type": terms["contract_type"],
            "day_close": float(close),
            "underlying_ticker": root,
            "day_last_updated_ns": row.get("window_end_ns") or 0,
        })
    return out


def _legs_by_expiry(chain: list[dict[str, Any]]) -> dict[str, dict[float, dict[str, float]]]:
    """``{expiry: {strike: {'call': px, 'put': px}}}`` for ATM lookup."""
    out: dict[str, dict[float, dict[str, float]]] = defaultdict(lambda: defaultdict(dict))
    for rec in chain:
        out[rec["details_expiration_date"]][rec["details_strike_price"]][
            rec["details_contract_type"]
        ] = rec["day_close"]
    return out


def _invert(price: float | None, F: float, K: float, T: float, r: float,
            kind: str) -> float | None:
    """IV for one leg, or None when the close carries no vol information.

    None covers two cases: a close outside the no-arbitrage bound (a crossed or
    stale print), and a close *at* the intrinsic floor, which inverts to exactly
    0.0. Never write that zero down: it means "no information", not zero vol.

    ``T`` is vol time, and the Black-76 price discounts with it too, not
    with money time. See docs/decisions/vol-time-and-money-time.md.
    """
    if price is None or price <= 0:
        return None
    try:
        vol = float(implied_vol(price, F, K, T, r, kind, F=F))
    except (ValueError, ZeroDivisionError, OverflowError):
        return None
    return vol if vol > 0.0 else None


def build_rows(
    bars: list[dict[str, Any]],
    d: date,
    roots: tuple[str, ...] = OPTION_ROOTS,
    data_root: Path | str | None = None,
    rate_fn: Callable[[date, float], float] | None = None,
    daycount: DayCount = DEFAULT_DAYCOUNT,
) -> list[dict[str, Any]]:
    """ATM term-structure records for one session; pure, so it is testable.

    ``rate_fn(as_of, T) -> float`` is injectable so tests need no rates
    warehouse; it defaults to the landed Treasury curve. ``daycount`` decides
    vol time only -- the rate tenor is money time and stays ACT/365 whatever
    is passed. Vol time runs to each root's settlement, so an AM-settled root
    (SPX, VIX, VIXW) gets less of it than a PM one on the same expiry date.
    """
    if rate_fn is None:
        def rate_fn(as_of: date, T: float) -> float:
            return rate_for(as_of, T, data_root)

    rows: list[dict[str, Any]] = []
    for root in roots:
        chain = bars_to_chain(bars, root)
        if not chain:
            continue

        def _rate_for_expiry(expiry: date, _root: str = root) -> float:
            return rate_fn(d, discount_year_fraction(d, expiry))

        forwards = forward_from_parity(chain, _rate_for_expiry, asof_date=d)
        legs = _legs_by_expiry(chain)
        # SPX monthlies and both VIX series settle at the open, so their
        # expiry session adds no variance (see pricing/daycount.py).
        am = is_am_settled(root)

        for fwd in forwards:
            expiry = date.fromisoformat(str(fwd["expiration_date"])[:10])
            dte = (expiry - d).days
            # A same-day expiry has T=0: no vol reproduces its price, and the
            # inversion would raise. The forward is still meaningful, but a
            # term-structure row without an IV is not, so it is skipped.
            if dte <= 0:
                continue
            T = daycount.year_fraction(d, expiry, am_settled=am)
            # dte > 0 does not imply T > 0: a span of closures, or the last day
            # before an AM expiry, counts zero sessions. No trading is left, so
            # skip the expiry. Never floor T.
            # See docs/decisions/zero-session-spans.md.
            if T <= 0:
                continue
            stamp = daycount.name_for(d, expiry, am_settled=am)
            F = float(fwd["forward"])
            r = _rate_for_expiry(expiry)

            strikes = legs.get(fwd["expiration_date"], {})
            # Only strikes quoting BOTH legs are eligible: day bars hold just
            # the contracts that traded, so the nearest strike is often
            # one-sided. A paired strike always exists here, because
            # forward_from_parity emits an expiry only when it found one.
            paired = {k: v for k, v in strikes.items() if "call" in v and "put" in v}
            if not paired:
                continue
            K = min(paired, key=lambda k: abs(k - F))
            call_px = strikes[K].get("call")
            put_px = strikes[K].get("put")

            call_iv = _invert(call_px, F, K, T, r, "call")
            put_iv = _invert(put_px, F, K, T, r, "put")
            got = [v for v in (call_iv, put_iv) if v is not None]

            rows.append({
                "date": d.isoformat(),
                "underlying": root,
                "expiration_date": fwd["expiration_date"],
                "dte": dte,
                "t_years": T,
                "daycount": stamp,
                "forward": F,
                "atm_strike": K,
                "call_price": call_px,
                "put_price": put_px,
                "call_iv": call_iv,
                "put_iv": put_iv,
                "atm_iv": (sum(got) / len(got)) if got else None,
                "rate": r,
                "pairs": int(fwd.get("pairs") or 0),
                "method": str(fwd.get("method") or ""),
                "src": SRC,
            })
    rows.sort(key=lambda x: (x["underlying"], x["expiration_date"]))
    return rows


def read_day_bars(settings: Settings, d: date) -> list[dict[str, Any]]:
    """Every day-bar row for one session, across all files in the partition."""
    import pyarrow.parquet as pq

    part = Path(settings.data_root) / "clean" / "option_day_bars" / f"dt={d.isoformat()}"
    if not part.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for path in sorted(part.glob("*.parquet")):
        rows.extend(
            pq.read_table(path, columns=["ticker", "close", "window_end_ns"]).to_pylist()
        )
    return rows


def write_rows(settings: Settings, d: date, rows: list[dict[str, Any]]) -> Path:
    """Write one session's rows, replacing this job's previous output.

    ``landing.replace_clean`` writes the new file first and only then moves the
    old ones aside, so a second run cannot double every row.
    """
    return landing.replace_clean(DATASET, d, rows, JOB, settings.data_root)


def build_for_date(
    settings: Settings, d: date, roots: tuple[str, ...] = OPTION_ROOTS,
    daycount: DayCount | None = None,
) -> list[dict[str, Any]]:
    """Read the partition and reduce it to term-structure rows.

    The curve is loaded once here rather than per expiry: it depends on the
    as-of date alone, and a chain has ~100 expiries.

    ``daycount`` defaults to the hybrid bound to this warehouse's calendar,
    not to a process-global ``DATA_ROOT``, so a staging rebuild cannot silently
    price off the box calendar.
    """
    if daycount is None:
        daycount = hybrid_for(settings.data_root)
    curve = load_curve(d, settings.data_root)
    return build_rows(
        read_day_bars(settings, d), d, roots, settings.data_root,
        rate_fn=lambda _as_of, T: curve.at(T),
        daycount=daycount,
    )


class TermStructureError(RuntimeError):
    """Raised when a session yields nothing, so run_job exits 1 and pings /fail."""


def _main_fn(
    args: argparse.Namespace, settings: Settings, logger: JsonlLogger
) -> dict[str, Any]:
    d = date.fromisoformat(args.date)
    roots = tuple(parse_underlyings(args.underlying, list(OPTION_ROOTS)))

    rows = build_for_date(settings, d, roots)
    if not rows:
        raise TermStructureError(
            f"no term structure for {d}: no option_day_bars, or no expiry "
            "quoting both a call and a put"
        )

    by_root: dict[str, int] = {}
    for r in rows:
        by_root[r["underlying"]] = by_root.get(r["underlying"], 0) + 1
    priced = [r for r in rows if r["atm_iv"] is not None]
    logger.log("term_structure", date=d.isoformat(), expiries=len(rows),
               priced=len(priced), by_root=by_root)
    print(f"PASS  {len(rows)} expiries ({len(priced)} with an IV)  "
          + "  ".join(f"{k}={v}" for k, v in sorted(by_root.items())), file=sys.stderr)

    if not args.dry_run:
        path = write_rows(settings, d, rows)
        print(f"PASS  wrote {path}", file=sys.stderr)
    return {"rows": len(rows), "priced": len(priced), "roots": len(by_root)}


def main(argv: list[str] | None = None) -> int:
    """CLI for the scheduled T-1 run; exits 0 on success, 1 on failure.

    ``--date`` defaults to the previous trading day on the configured
    DATA_ROOT's calendar; an explicit ``--date D`` or ``--date=D`` always wins.
    ``scripts/build_term_structure.py`` calls :func:`build_for_date` directly,
    so a rebuild of the archive neither pings a monitor nor trips the gate.
    """
    # with_default_date adds T-1 unless the caller passed a date, in either
    # argparse form, and finds T-1 on the configured root's calendar.
    argv = with_default_date(list(argv) if argv is not None else sys.argv[1:])
    return run_job(JOB, _main_fn, argv)  # run_job exits; return is for tests


if __name__ == "__main__":
    raise SystemExit(main())
