"""ATM implied-vol term structure, one row per (date, root, expiry).

**Prices** are each contract's last trade in the hour before the close
(``pricing/closing_marks.py``). Strike and expiry come out of the OPRA symbol
(:func:`ingest.jobs.parse_option_ticker`).

**The forward comes from put-call parity,** because no index level is entitled
on this tier: ``F = K + e^{rT}(C - P)`` at the strike with the smallest
``|C - P|``. For VIX this is the VX future of that expiry, not a spot VIX. An
SPY, SPX or SPXW expiry with too few call/put pairs takes its forward from the
expiries around it (``method`` is then ``interp``).

**ATM is the strike nearest the forward** that has both a call and a put. Both
vols are written out, and ``atm_iv`` is their mean. When that strike is also
the one parity chose, the two vols are equal by construction, so their
agreement proves nothing.

Pricing is in the forward measure: ``S = F``, with ``q`` implied from ``F``,
which reduces BSM to Black-76.

The reasons are in docs/decisions/closing-price-reductions.md.

Run: ``python -m pricing.term_structure [--date YYYY-MM-DD] [--underlying SPXW,VIX]``
(default date: the previous trading day). For the archive, use
``scripts/build_term_structure.py``.
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import Any, NamedTuple

from ingest.common import landing
from ingest.common.cli import run_job, with_default_date
from ingest.common.config import Settings
from ingest.common.logging_utils import JsonlLogger
from ingest.common.rates import load_session_curve
from ingest.jobs import (
    OPTION_ROOTS,
    parse_option_ticker,
    parse_underlyings,
)
from pricing.closing_marks import SRC, closing_forwards, read_closing_marks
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

# There is no DAYS_PER_YEAR here, on purpose. Money time is
# ``discount_year_fraction``; vol time is the passed ``daycount``. See
# docs/decisions/vol-time-and-money-time.md.


def bars_to_chain(rows: list[dict[str, Any]], root: str) -> list[dict[str, Any]]:
    """Closing prices -> snapshot-shaped records for ``forward_from_parity``.

    Only the fields that parity reads are filled in. Public because
    ``pricing.surface`` fits its smiles off the same chain: both must recover
    the forward the same way, or they would disagree on F for the same day.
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


class ExpiryTerms(NamedTuple):
    """What a fit needs to know about one expiry, besides its prices."""

    fwd: dict[str, Any]  # the row of closing_forwards
    dte: int
    T: float  # vol time, in the convention that ``stamp`` names
    stamp: str
    F: float
    r: float


def expiry_terms(
    chain: list[dict[str, Any]], root: str, d: date,
    rate_fn: Callable[[date, float], float], daycount: DayCount,
) -> Iterator[ExpiryTerms]:
    """The terms of each expiry in ``chain`` that still has vol time left.

    Public because ``pricing.surface`` fits the same expiries.
    """
    def rate_for_expiry(expiry: date) -> float:
        return rate_fn(d, discount_year_fraction(d, expiry))

    # AM-settled roots settle at the open, so their expiry session adds no
    # variance. See docs/decisions/settlement-and-half-days.md.
    am = is_am_settled(root)
    for fwd in closing_forwards(chain, root, d, rate_for_expiry):
        expiry = date.fromisoformat(str(fwd["expiration_date"])[:10])
        dte = (expiry - d).days
        # A same-day expiry has T=0, and no vol reproduces its price.
        if dte <= 0:
            continue
        T = daycount.year_fraction(d, expiry, am_settled=am)
        # Vol time can be zero with dte > 0: no session is left before the
        # expiry. Skip it, and never set a minimum T. See
        # docs/decisions/zero-session-spans.md.
        if T <= 0:
            continue
        yield ExpiryTerms(
            fwd, dte, T, daycount.name_for(d, expiry, am_settled=am),
            float(fwd["forward"]), rate_for_expiry(expiry),
        )


def _invert(price: float | None, F: float, K: float, T: float, r: float,
            kind: str) -> float | None:
    """IV for one leg, or None when the close carries no vol information.

    * A price above the no-arbitrage bound raises out of the solver. It is a
      crossed or stale print, so it is not tried again with a changed input.
    * A price *at* the intrinsic floor inverts to exactly 0.0. That means the
      price says nothing, not that the market implied no volatility, so it
      becomes None too.

    ``T`` is vol time, and the Black-76 price discounts with it too, not
    with money time. See ``pricing/daycount.py`` for why that is accepted.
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

    ``rate_fn(as_of, T) -> float`` defaults to the Treasury curve the daily
    job saw. ``daycount`` decides vol time only: the rate tenor is money time
    and stays ACT/365 whatever is passed. Vol time runs to each root's
    settlement, so an AM-settled root (SPX, VIX, VIXW) gets less of it than a
    PM one on the same expiry date.
    """
    if rate_fn is None:
        def rate_fn(as_of: date, T: float) -> float:
            return load_session_curve(as_of, data_root).at(T)

    rows: list[dict[str, Any]] = []
    for root in roots:
        chain = bars_to_chain(bars, root)
        if not chain:
            continue
        legs = _legs_by_expiry(chain)
        for fwd, dte, T, stamp, F, r in expiry_terms(chain, root, d, rate_fn, daycount):
            strikes = legs.get(fwd["expiration_date"], {})
            # Both legs must have traded. The strike nearest the forward often
            # has one side only, and one leg is not an ATM point. An expiry
            # whose forward came from its neighbours can have no such strike.
            paired = {k: v for k, v in strikes.items() if "call" in v and "put" in v}
            if not paired:
                continue
            K = min(paired, key=lambda k: abs(k - F))
            call_px, put_px = paired[K]["call"], paired[K]["put"]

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


def write_rows(settings: Settings, d: date, rows: list[dict[str, Any]]) -> Path:
    """Write one session's rows, replacing this job's previous output.

    ``write_clean`` would add a second file, and a reader of the whole
    partition would then see every ``(date, root, expiry)`` twice.
    """
    return landing.replace_clean(DATASET, d, rows, JOB, settings.data_root)


def build_for_date(
    settings: Settings, d: date, roots: tuple[str, ...] = OPTION_ROOTS,
    daycount: DayCount | None = None,
) -> list[dict[str, Any]]:
    """Read the partition and reduce it to term-structure rows.

    ``daycount`` defaults to the hybrid bound to this warehouse's calendar, not
    to a process-global ``DATA_ROOT``, so a staging rebuild cannot silently
    price off the box calendar.
    """
    if daycount is None:
        daycount = hybrid_for(settings.data_root)
    curve = load_session_curve(d, settings.data_root)
    return build_rows(
        read_closing_marks(settings, d), d, roots, settings.data_root,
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
            f"no term structure for {d}: no option_minute_bars, or no expiry "
            "with both a call and a put traded in the last hour"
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

    ``--date`` defaults to the previous trading day, so a Saturday run builds
    Friday's session. Bulk history does *not* come through here:
    ``scripts/build_term_structure.py`` calls :func:`build_for_date` directly,
    so a backfill neither pings a monitor nor trips the trading-day gate.
    """
    argv = with_default_date(list(argv) if argv is not None else sys.argv[1:])
    return run_job(JOB, _main_fn, argv)  # run_job exits; return is for tests


if __name__ == "__main__":
    raise SystemExit(main())
