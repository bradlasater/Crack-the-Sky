"""Glue from marketdata Contract/Quote/Forward to pricing scalars.

Single-quote helpers (:func:`price_quote`, :func:`greeks_quote`,
:func:`implied_vol_quote`) read spot, strike, expiry, call/put, and a parity
forward. They never read vendor greeks or vendor implied volatility.

:func:`greeks_asof` is the warehouse consumer: as-of snapshot → own IV → own
Greeks. Vendor ``greeks_*`` / ``implied_volatility`` are copied onto the
result as diagnostics and signed diffs (own − vendor). They are not inputs.
Vendor theta is per calendar day and vega per 1% vol, so ``diff_theta`` and
``diff_vega`` are computed against the unit-aligned values (×365, ×100 —
the same conversions ``pricing.drift_check`` compares with); the raw vendor
columns are also carried unchanged.

Four things here are load-bearing on this data feed:

* **Expiry is an instant.** Settlement is 16:00 ET for SPY/SPXW (PM) and
  09:30 ET for AM-settled SPX monthlies and both VIX series
  (:data:`marketdata.opra.SETTLEMENT_ET`). On a half day the close is 13:00 ET:
  :func:`expiry_instant` and :func:`year_fraction` take an optional session
  calendar for that, and a caller that passes nothing keeps the nominal time.
  See docs/decisions/settlement-and-half-days.md.
* **Every price here is a traded price, never a mid.** Option NBBO is 403 on
  this tier, so there is no bid, ask or spread anywhere in the warehouse. An
  inverted IV carries an unknown offset from the mid, widest in the OTM wings;
  it is not a symmetric error that averages out. Stale last trades are skipped.
  See docs/decisions/traded-prices-only.md.
* **The discount rate comes from the landed Treasury curve** when the caller
  passes ``r=None``, interpolated to the contract's own maturity
  (:mod:`pricing.rates`). An explicit ``r`` wins. There is no default rate.
* **SPX has no spot.** The snapshot carries ``underlying_price = null`` for the
  whole SPX chain. Pass the per-expiry parity ``Forward`` and pricing switches
  to Black-76.

Market price rule
-----------------
Invert ``last_trade_price`` when it is present, else ``day_close`` (see
:attr:`marketdata.types.Quote.market_price`). A missing price is skipped. A
price outside discounted no-arbitrage bounds raises ``ValueError`` — never NaN.
A last trade older than ``max_trade_age_ns`` at the as-of is stale and skipped
(counted in ``ChainCounts.n_stale``, never a ``day_close`` fallback);
below-intrinsic rejects are counted separately inside the uninvertible tally.

Greeks engine per root
----------------------
SPX/SPXW/VIX/VIXW → European BSM. SPY → American CRR. The IV invert follows
the *engine*, not the contract's exercise style: :func:`implied_vol_quote`
routes American-engine rows to :func:`pricing.iv.implied_vol_american` so
the reprice identity closes on the same tree. ``european_iv=True`` /
``--euro-iv`` pins every invert back to closed-form BSM for an A/B.
Chain CRR uses ``crr_steps`` (default 51, vs 401 on the single-quote engine)
so a short ATM slice is tractable. Pass ``spy_american_moneyness`` to
CRR-price only SPY strikes within that fraction of the forward and
European-price the rest. See docs/decisions/iv-follows-engine.md.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq

from marketdata.catalog import CatalogError, SchemaError, files_by_underlying, read_asof
from marketdata.opra import ALLOWED_ROOTS, root_underlying, settlement_time_et
from marketdata.types import (
    Contract,
    Forward,
    Quote,
    forward_from_record,
    quotes_from_snapshot_rows,
)
from marketdata.validate import narrow_roots, validate_table
from pricing.bsm import CallPut, resolve_q
from pricing.calendar import EARLY_CLOSE_ET, SessionCalendar
from pricing.conventions import (
    CALENDAR_DAYS_PER_YEAR,
    DEFAULT_CONVENTIONS,
    GreeksCatalog,
    GreeksConventions,
)
from pricing.engine import AmericanCRR, Engine, EuropeanBSM
from pricing.iv import BelowIntrinsicError
from pricing.iv import implied_vol as invert_iv
from pricing.iv import implied_vol_american as invert_iv_american
from pricing.rates import RateCurveError, rate_for

ET = ZoneInfo("America/New_York")

# Engines are chosen by the contract's own exercise style: valuing SPY as
# European silently drops the early-exercise premium. Callers can still pass
# `engine=` to override.
_ENGINES: dict[str, Engine] = {
    "european": EuropeanBSM(),
    "american": AmericanCRR(),
}

# CRR bump-and-revalue at 401 steps is the single-quote default; a full SPY
# chain at that depth is not a reasonable CLI. 51 steps stays American.
CHAIN_CRR_STEPS = 51

# A last-priced row whose trade printed more than this long before the as-of is
# stale and skipped. Options stop trading at 16:15 ET, so at the canary's 16:40
# anything under ~30 min would skip every row.
# See docs/decisions/traded-prices-only.md.
DEFAULT_MAX_TRADE_AGE_MIN = 60.0
DEFAULT_MAX_TRADE_AGE_NS = int(DEFAULT_MAX_TRADE_AGE_MIN * 60 * 1e9)

# Vendor snapshot units differ from ours: theta is per calendar day, vega per
# 1% vol. Same conversions as pricing.drift_check (kept here to avoid a cycle).
_VENDOR_THETA_TO_YEAR = float(CALENDAR_DAYS_PER_YEAR)
_VENDOR_VEGA_TO_PER_1 = 100.0

Uninvertible = Literal["raise", "skip"]


class ChainError(ValueError):
    """Fail-loud error proving warehouse → own IV → own Greeks."""


@dataclass
class ChainCounts:
    """Skip / priced tallies from one :func:`greeks_asof` pass.

    Expired (T≤0), missing last/close, stale last-trade (``n_stale``),
    outside no-arbitrage bounds (``n_uninvertible``; the below-intrinsic
    subset is ``n_below_intrinsic``), and (when ``moneyness`` is set) far-OTM
    rows are omitted from the table rather than written as NaN. The daily
    drift job reports these counts.
    """

    n_quotes: int = 0
    n_priced: int = 0
    n_expired: int = 0
    n_no_price: int = 0
    n_uninvertible: int = 0
    n_below_intrinsic: int = 0
    n_stale: int = 0
    n_no_asof: int = 0
    n_otm: int = 0


def engine_for(contract: Contract) -> Engine:
    """Default pricing engine for a contract's exercise style."""
    try:
        return _ENGINES[contract.exercise_style]
    except KeyError:
        raise ValueError(
            f"no engine for exercise_style {contract.exercise_style!r}; "
            f"known: {sorted(_ENGINES)}"
        ) from None


def expiry_instant(
    contract: Contract, calendar: SessionCalendar | None = None
) -> datetime:
    """The moment ``contract`` settles, as an aware UTC datetime.

    16:00 ET for SPY and SPXW (PM-settled); 09:30 ET for AM-settled SPX
    monthlies and both VIX series. See :data:`marketdata.opra.SETTLEMENT_ET`.

    Those are the times on a *full* session. Pass a
    :class:`~pricing.calendar.SessionCalendar` to move a PM settlement to the
    13:00 ET close of a half day. AM-settled roots never consult the calendar.
    For a PM-settled root outside the calendar's window the
    :class:`~pricing.calendar.CalendarRangeError` propagates deliberately:
    16:00 there would be a guess.
    """
    hour, minute = settlement_time_et(contract.root)
    if (
        calendar is not None
        and (hour, minute) > EARLY_CLOSE_ET
        and calendar.is_early_close(contract.expiry)
    ):
        hour, minute = EARLY_CLOSE_ET
    local = datetime(
        contract.expiry.year, contract.expiry.month, contract.expiry.day,
        hour, minute, tzinfo=ET,
    )
    return local.astimezone(UTC)


def year_fraction(
    contract: Contract,
    asof_ns: int,
    *,
    days: int = 365,
    calendar: SessionCalendar | None = None,
) -> float:
    """ACT/365 year fraction from the as-of instant to the settlement instant.

    ``calendar`` is forwarded to :func:`expiry_instant`. Without one, a
    PM-settled contract expiring on a half day still prices as live for the
    three hours after it has settled.
    """
    settles = expiry_instant(contract, calendar)
    t = (settles.timestamp() * 1e9 - asof_ns) / (days * 86400.0 * 1e9)
    if t <= 0:
        raise ValueError(
            f"non-positive T: {contract.ticker or contract.root} settles "
            f"{settles.isoformat()}, asof_ns={asof_ns}"
        )
    return t


def require_asof(quote: Quote) -> int:
    """The quote's as-of stamp, or a clear error.

    Checked before the year fraction is computed: an untraded contract has
    ``asof_ns=None`` and passing that into date arithmetic raises an opaque
    TypeError instead of naming the problem.
    """
    if quote.asof_ns is None:
        raise ValueError(
            f"{quote.contract.ticker or quote.contract.root}: quote has no "
            "asof_ns (an untraded contract with no underlying stamp)"
        )
    return int(quote.asof_ns)


def resolve_r(
    quote: Quote,
    r: float | None,
    T: float,
    *,
    data_root: str | os.PathLike[str] | None = None,
) -> float:
    """Explicit ``r`` if given, else the curve for this quote's date and T.

    The curve is read from ``data_root`` (``DATA_ROOT`` when ``None``), the
    same warehouse the quotes came from. Fails loudly when the curve is
    unavailable: a silently substituted default rate is invisible in the
    output and quietly wrong in every downstream IV.
    """
    if r is not None:
        return float(r)
    if quote.asof_ns is None:
        raise ValueError("cannot resolve r: quote has no asof_ns")
    asof = datetime.fromtimestamp(quote.asof_ns / 1e9, tz=UTC).astimezone(ET).date()
    try:
        return rate_for(asof, T, data_root)
    except RateCurveError as exc:
        raise ValueError(
            f"no Treasury curve at or before {asof} to price "
            f"{quote.contract.ticker or quote.contract.root}; run "
            "`python -m ingest.jobs.rates_sync` or pass r= explicitly"
        ) from exc


def price_quote(
    quote: Quote,
    *,
    r: float | None = None,
    sigma: float,
    q: float | None = None,
    forward: Forward | None = None,
    engine: Engine | None = None,
    data_root: str | os.PathLike[str] | None = None,
) -> float:
    """Price using quote.underlying_price and contract fields — not vendor IV."""
    T = year_fraction(quote.contract, require_asof(quote))
    rate = resolve_r(quote, r, T, data_root=data_root)
    S, T, cp, F = _spot_t_cp(quote, forward, rate)
    eng = engine or engine_for(quote.contract)
    return float(eng.price(S, quote.contract.strike, T, rate, sigma, cp, q=q, F=F))


def greeks_quote(
    quote: Quote,
    *,
    r: float | None = None,
    sigma: float,
    q: float | None = None,
    forward: Forward | None = None,
    engine: Engine | None = None,
    conventions: GreeksConventions = DEFAULT_CONVENTIONS,
    data_root: str | os.PathLike[str] | None = None,
) -> GreeksCatalog:
    """Greeks from market spot and our σ. Vendor greeks on the quote are ignored."""
    T = year_fraction(quote.contract, require_asof(quote))
    rate = resolve_r(quote, r, T, data_root=data_root)
    S, T, cp, F = _spot_t_cp(quote, forward, rate)
    eng = engine or engine_for(quote.contract)
    return eng.greeks(
        S, quote.contract.strike, T, rate, sigma, cp, q=q, F=F, conventions=conventions
    )


def iv_engine_name(engine: Engine | None) -> str:
    """Name of the inverter :func:`implied_vol_quote` would use.

    Mirrors ``Engine.name`` so a row can report which inverter produced its
    sigma next to which engine produced its Greeks.
    """
    return "american_crr" if isinstance(engine, AmericanCRR) else "european_bsm"


def implied_vol_quote(
    quote: Quote,
    *,
    r: float | None = None,
    q: float | None = None,
    forward: Forward | None = None,
    engine: Engine | None = None,
    data_root: str | os.PathLike[str] | None = None,
) -> float:
    """Invert the quote's last/close; ignore the vendor IV diagnostic.

    The inverter follows the **engine**, not the contract's exercise style:
    :func:`_chain_engine` prices some American contracts with ``EuropeanBSM``,
    and inverting those on the tree would put the early-exercise premium into
    the reprice residual. With ``engine=None`` the caller gets the European
    invert, which is what every non-chain call wants.
    """
    px = quote.market_price
    if px is None:
        raise ValueError("quote has no last or day_close to invert")
    T = year_fraction(quote.contract, require_asof(quote))
    rate = resolve_r(quote, r, T, data_root=data_root)
    S, T, cp, F = _spot_t_cp(quote, forward, rate)
    if isinstance(engine, AmericanCRR):
        # n_steps must match the tree that reprices this row: sigma is the
        # value that reproduces the price on *that* tree, and a finer one
        # reprices it slightly differently.
        return invert_iv_american(
            px, S, quote.contract.strike, T, rate, cp, q=q, F=F,
            n_steps=engine.n_steps,
        )
    return invert_iv(px, S, quote.contract.strike, T, rate, cp, q=q, F=F)


def _spot_t_cp(
    quote: Quote, forward: Forward | None, r: float
) -> tuple[float, float, CallPut, float | None]:
    """Resolve ``(S, T, call_put, F)`` for one quote.

    When the snapshot carries no ``underlying_price`` -- which is the entire
    SPX chain on this tier -- fall back to the parity forward and price in
    Black-76 terms: ``S = F e^{-rT}`` with ``q = 0`` makes
    ``d1 = (ln(F/K) + sigma^2 T/2)/(sigma sqrt(T))`` and
    ``price = e^{-rT}[F N(d1) - K N(d2)]`` fall out of the existing BSM code
    with no new maths. Delta is then with respect to that synthetic spot.
    """
    if quote.asof_ns is None:
        raise ValueError("quote has no asof_ns")
    T = year_fraction(quote.contract, quote.asof_ns)
    cp: CallPut = quote.contract.call_put

    if quote.underlying_price is not None:
        S = float(quote.underlying_price)
        return S, T, cp, (None if forward is None else float(forward.forward))

    if forward is None:
        raise ValueError(
            f"{quote.contract.ticker or quote.contract.root}: snapshot has no "
            "underlying_price (expected for SPX -- the index level is not "
            "entitled on this tier) and no parity forward was supplied; pass "
            "the matching forwards row"
        )
    if forward.expiry != quote.contract.expiry:
        raise ValueError(
            f"forward expiry {forward.expiry} does not match contract expiry "
            f"{quote.contract.expiry}"
        )
    # Black-76 via the synthetic spot; q resolves to 0 inside resolve_q.
    return float(forward.forward) * math.exp(-r * T), T, cp, None


# ---------------------------------------------------------------------------
# As-of chain: warehouse snapshot + forwards → own IV → own Greeks
# ---------------------------------------------------------------------------

CHAIN_SCHEMA = pa.schema(
    [
        pa.field("ticker", pa.string()),
        pa.field("root", pa.string()),
        pa.field("underlying", pa.string()),
        pa.field("expiry", pa.string()),
        pa.field("call_put", pa.string()),
        pa.field("strike", pa.float64()),
        pa.field("exercise_style", pa.string()),
        pa.field("greeks_engine", pa.string()),
        pa.field("iv_engine", pa.string()),
        pa.field("asof_ns", pa.int64()),
        pa.field("T", pa.float64()),
        pa.field("r", pa.float64()),
        pa.field("q", pa.float64()),
        pa.field("F", pa.float64()),
        pa.field("S", pa.float64()),
        pa.field("market_price", pa.float64()),
        pa.field("price_source", pa.string()),
        pa.field("own_iv", pa.float64()),
        pa.field("own_price", pa.float64()),
        pa.field("own_delta", pa.float64()),
        pa.field("own_gamma", pa.float64()),
        pa.field("own_theta", pa.float64()),
        pa.field("own_vega", pa.float64()),
        pa.field("vendor_iv", pa.float64()),
        pa.field("vendor_delta", pa.float64()),
        pa.field("vendor_gamma", pa.float64()),
        pa.field("vendor_theta", pa.float64()),
        pa.field("vendor_vega", pa.float64()),
        pa.field("diff_iv", pa.float64()),
        pa.field("diff_delta", pa.float64()),
        pa.field("diff_gamma", pa.float64()),
        pa.field("diff_theta", pa.float64()),
        pa.field("diff_vega", pa.float64()),
    ]
)


def canonical_underlying(label: str) -> str:
    """``I:SPX`` and ``SPX`` are the same underlier for joining forwards."""
    u = str(label or "").strip().upper()
    return u[2:] if u.startswith("I:") else u


def _finite(value: Any, name: str) -> float:
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"non-finite {name}: {value!r}")
    return out


def _opt_finite(value: Any) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _signed_diff(own: float, vendor: float | None) -> float | None:
    if vendor is None:
        return None
    return own - vendor


def _price_source(quote: Quote) -> str:
    if quote.last is not None:
        return "last"
    return "close"


def _require_checks(checks: list[Any], *, what: str) -> None:
    failed = [c for c in checks if c.status == "FAIL"]
    if not failed:
        return
    detail = "; ".join(f"{c.name}: {c.detail}" for c in failed)
    raise ChainError(f"{what}: {detail}")


def index_forwards(table: pa.Table) -> dict[tuple[str, date], Forward]:
    """Map ``(canonical underlying, expiry)`` → Forward. Duplicates are errors."""
    out: dict[tuple[str, date], Forward] = {}
    for rec in table.to_pylist():
        fwd = forward_from_record(rec)
        root = canonical_underlying(fwd.underlying)
        if not root:
            raise ChainError("forwards row missing underlying_ticker")
        if not math.isfinite(fwd.forward) or fwd.forward <= 0:
            raise ChainError(
                f"invalid forward {fwd.forward!r} for {root} {fwd.expiry}"
            )
        key = (root, fwd.expiry)
        if key in out:
            raise ChainError(f"duplicate forward for {root} {fwd.expiry}")
        out[key] = fwd
    if not out:
        raise ChainError("no valid forwards rows")
    return out


def match_forward(
    contract: Contract, forwards: dict[tuple[str, date], Forward]
) -> Forward:
    key = (canonical_underlying(contract.underlying), contract.expiry)
    try:
        return forwards[key]
    except KeyError:
        raise ChainError(
            f"no forward for {contract.ticker or contract.root} "
            f"underlying={key[0]} expiry={key[1].isoformat()}"
        ) from None


def _beyond_moneyness(strike: float, forward: float, pct: float) -> bool:
    """True when ``|K/F − 1| > pct``, compared in strike units.

    ``abs(K/F - 1) > pct`` drops the documented 5% edge in IEEE-754
    (``105/100 - 1`` rounds above 0.05). Same form as
    :func:`pricing.drift_check.is_atm`.
    """
    if forward <= 0:
        return True
    return abs(strike - forward) > pct * forward


def _chain_engine(
    contract: Contract,
    forward: Forward,
    *,
    crr_steps: int,
    spy_american_moneyness: float | None,
) -> Engine:
    if contract.exercise_style != "american":
        return EuropeanBSM()
    if spy_american_moneyness is not None and _beyond_moneyness(
        float(contract.strike), float(forward.forward), spy_american_moneyness
    ):
        return EuropeanBSM()
    return AmericanCRR(n_steps=crr_steps)


def _vendor_diagnostics(quote: Quote) -> dict[str, float | None]:
    """Copy vendor IV/greeks for diffs. Not consumed by invert or Engine."""
    vendor_iv = _opt_finite(quote.vendor_implied_volatility)
    vendor_delta = _opt_finite(quote.vendor_delta)
    vendor_gamma = _opt_finite(quote.vendor_gamma)
    vendor_theta = _opt_finite(quote.vendor_theta)
    vendor_vega = _opt_finite(quote.vendor_vega)
    return {
        "vendor_iv": vendor_iv,
        "vendor_delta": vendor_delta,
        "vendor_gamma": vendor_gamma,
        "vendor_theta": vendor_theta,
        "vendor_vega": vendor_vega,
    }


def greeks_asof(
    dt: date,
    asof_ns: int | None = None,
    *,
    r: float | None = None,
    data_root: str | os.PathLike[str] | None = None,
    roots: tuple[str, ...] = ALLOWED_ROOTS,
    crr_steps: int = CHAIN_CRR_STEPS,
    spy_american_moneyness: float | None = None,
    moneyness: float | None = None,
    uninvertible: Uninvertible = "raise",
    max_rows: int | None = None,
    max_trade_age_ns: int | None = DEFAULT_MAX_TRADE_AGE_NS,
    conventions: GreeksConventions = DEFAULT_CONVENTIONS,
    counts: ChainCounts | None = None,
    european_iv: bool = False,
    session_close_ns: int | None = None,
) -> pa.Table:
    """Last snapshots and forwards at or before ``asof_ns`` → own IV and Greeks.

    Extra or missing parquet columns are :class:`~marketdata.catalog.SchemaError`.
    Foreign roots, mixed underlyings vs ``roots``, required-nulls, and an empty
    allowlisted root are :class:`ChainError`. A market price outside discounted
    bounds raises ``ValueError`` when ``uninvertible="raise"`` (never NaN).
    Expired (T≤0) rows and rows with no last/close are omitted; an empty
    result is an error. Pass ``counts`` to recover those skip tallies.

    With ``asof_ns=None`` the newest file per underlying is read and each row
    is priced at its quote's own stamp, which can be the trade time (see
    :func:`latest_stamp_ns`). Pass one explicit instant when T and the trade
    age matter; the CLI does.

    Each row's sigma is inverted with the engine that row is priced with, so
    an American row round-trips through the tree rather than through closed
    form; ``iv_engine`` records which. ``european_iv=True`` forces the
    European invert everywhere, reproducing the behaviour from before the
    American solver existed for an A/B comparison.

    ``moneyness`` (if set) skips strikes farther than that fraction of the
    parity forward so a scheduled CRR pass can stay on an ATM slice.
    ``max_rows`` (if set) caps **American CRR** rows only; remaining American
    names are European-priced so an SPX-first file concat cannot starve SPY.
    ``max_trade_age_ns`` skips last-priced rows whose trade stamp is older
    than the as-of by more than that many ns (stale prints invert to
    fabricated IVs; there is deliberately no ``day_close`` fallback). Rows
    priced off ``day_close``, and ``last`` prints with no trade stamp, are
    not age-filtered. Pass ``None`` to disable.

    ``session_close_ns`` (if set) is the real close of session ``dt``. From
    that instant on, every contract that expires on ``dt`` counts as expired.
    It matters only on a half day: SPY and SPXW settle at 13:00 ET then, but
    :func:`expiry_instant` without a calendar still says 16:00, so they would
    be priced as live for three more hours. On a full session the two times
    are equal and nothing changes. Contracts that expire on a *later* half day
    still get the 16:00 time.
    """
    # r=None means "resolve per contract from the Treasury curve"; only an
    # explicitly supplied rate has to be finite.
    if r is not None and not math.isfinite(r):
        raise ChainError(f"non-finite r: {r!r}")
    allow = narrow_roots(roots)
    if uninvertible not in ("raise", "skip"):
        raise ChainError(f"uninvertible must be raise/skip, got {uninvertible!r}")
    if crr_steps < 2:
        raise ChainError("crr_steps must be >= 2")
    if max_rows is not None and max_rows <= 0:
        raise ChainError("max_rows must be positive")
    if moneyness is not None and moneyness <= 0:
        raise ChainError("moneyness must be positive")
    if max_trade_age_ns is not None and max_trade_age_ns <= 0:
        raise ChainError("max_trade_age_ns must be positive (None disables)")

    snapshots = read_asof("option_snapshots", dt, asof_ns=asof_ns, data_root=data_root)
    forwards_table = read_asof("forwards", dt, asof_ns=asof_ns, data_root=data_root)
    _require_checks(
        validate_table(snapshots, "option_snapshots", roots=allow),
        what="option_snapshots",
    )
    _require_checks(
        validate_table(forwards_table, "forwards", roots=allow),
        what="forwards",
    )

    fwd_index = index_forwards(forwards_table)
    quotes = quotes_from_snapshot_rows(snapshots)
    rows: list[dict[str, Any]] = []
    n_expired = 0
    n_no_price = 0
    n_no_asof = 0
    n_skipped = 0
    n_below_intrinsic = 0
    n_stale = 0
    n_otm = 0
    n_crr = 0

    for quote in quotes:
        if quote.contract.root not in allow:
            raise ChainError(
                f"foreign OPRA root {quote.contract.root!r} in "
                f"{quote.contract.ticker!r}; allowlist is {allow}"
            )
        priced_asof = asof_ns if asof_ns is not None else quote.asof_ns
        if priced_asof is None:
            # Untraded VIX contracts carry no timestamp at all. Count a skip:
            # one unquoted wing must not abort the chain.
            n_no_asof += 1
            continue
        qte = replace(quote, asof_ns=int(priced_asof))

        if (
            session_close_ns is not None
            and qte.contract.expiry == dt
            and int(priced_asof) >= session_close_ns
        ):
            n_expired += 1
            continue
        try:
            year_fraction(qte.contract, int(priced_asof))
        except ValueError:
            n_expired += 1
            continue

        if qte.market_price is None:
            n_no_price += 1
            continue

        # A stale last trade against today's spot fabricates an IV. Skip,
        # count, and do NOT fall back to day_close, which is not a
        # contemporaneous price either. Rows priced off day_close (last is
        # None) and prints with no trade stamp are not age-filtered.
        if (
            max_trade_age_ns is not None
            and qte.last is not None
            and qte.last_trade_asof_ns is not None
            and int(priced_asof) - qte.last_trade_asof_ns > max_trade_age_ns
        ):
            n_stale += 1
            continue

        try:
            fwd = match_forward(qte.contract, fwd_index)
        except ChainError:
            if uninvertible == "raise":
                raise
            n_skipped += 1
            continue

        if moneyness is not None and _beyond_moneyness(
            float(qte.contract.strike), float(fwd.forward), moneyness
        ):
            n_otm += 1
            continue

        try:
            eng = _chain_engine(
                qte.contract,
                fwd,
                crr_steps=crr_steps,
                spy_american_moneyness=spy_american_moneyness,
            )
            if (
                max_rows is not None
                and eng.name == "american_crr"
                and n_crr >= max_rows
            ):
                eng = EuropeanBSM()
            # Resolve the rate once per quote, so the q_out reconstruction below
            # uses the same rate as the IV it is reconciling against.
            rate = resolve_r(
                qte, r, year_fraction(qte.contract, qte.asof_ns), data_root=data_root
            )
            # The inverter follows the engine this row will be repriced with,
            # so the reprice identity closes. --euro-iv pins it to European.
            iv_eng = None if european_iv else eng
            own_iv = implied_vol_quote(qte, r=rate, forward=fwd, engine=iv_eng)
            if not math.isfinite(own_iv):
                raise ValueError(f"{qte.contract.ticker}: inverted IV is not finite")
            if own_iv <= 0:
                raise ValueError(
                    f"{qte.contract.ticker}: inverted IV is {own_iv}; "
                    "engines require sigma > 0 (price at the intrinsic bound)"
                )
            catalog = greeks_quote(
                qte, r=rate, sigma=own_iv, forward=fwd, engine=eng,
                conventions=conventions,
            )
            S, T, _cp, F_passed = _spot_t_cp(qte, fwd, rate)
            q_out = (
                float(resolve_q(S, T, rate, F=F_passed))
                if F_passed is not None
                else 0.0
            )
            own_price = _finite(catalog.price, "own_price")
            own_delta = _finite(catalog.delta, "own_delta")
            own_gamma = _finite(catalog.gamma, "own_gamma")
            own_theta = _finite(catalog.theta, "own_theta")
            own_vega = _finite(catalog.vega, "own_vega")
        except ChainError:
            raise
        except ValueError as exc:
            if uninvertible == "raise":
                raise
            if isinstance(exc, BelowIntrinsicError):
                n_below_intrinsic += 1
            n_skipped += 1
            continue

        vendor = _vendor_diagnostics(qte)
        # diff_theta/diff_vega are against the unit-aligned vendor values;
        # the raw vendor columns are carried unchanged above.
        vendor_theta_year = (
            None
            if vendor["vendor_theta"] is None
            else vendor["vendor_theta"] * _VENDOR_THETA_TO_YEAR
        )
        vendor_vega_per_1 = (
            None
            if vendor["vendor_vega"] is None
            else vendor["vendor_vega"] * _VENDOR_VEGA_TO_PER_1
        )
        rows.append(
            {
                "ticker": qte.contract.ticker,
                "root": qte.contract.root,
                "underlying": qte.contract.underlying,
                "expiry": qte.contract.expiry.isoformat(),
                "call_put": qte.contract.call_put,
                "strike": float(qte.contract.strike),
                "exercise_style": qte.contract.exercise_style,
                "greeks_engine": eng.name,
                "iv_engine": iv_engine_name(iv_eng),
                "asof_ns": int(qte.asof_ns),
                "T": float(T),
                # The rate actually used for THIS contract. With r=None it is
                # the curve interpolated to this maturity, so a single scalar
                # would misreport every row but one.
                "r": float(rate),
                "q": float(q_out),
                "F": float(fwd.forward),
                "S": float(S),
                "market_price": float(qte.market_price),
                "price_source": _price_source(qte),
                "own_iv": float(own_iv),
                "own_price": own_price,
                "own_delta": own_delta,
                "own_gamma": own_gamma,
                "own_theta": own_theta,
                "own_vega": own_vega,
                "vendor_iv": vendor["vendor_iv"],
                "vendor_delta": vendor["vendor_delta"],
                "vendor_gamma": vendor["vendor_gamma"],
                "vendor_theta": vendor["vendor_theta"],
                "vendor_vega": vendor["vendor_vega"],
                "diff_iv": _signed_diff(float(own_iv), vendor["vendor_iv"]),
                "diff_delta": _signed_diff(own_delta, vendor["vendor_delta"]),
                "diff_gamma": _signed_diff(own_gamma, vendor["vendor_gamma"]),
                "diff_theta": _signed_diff(own_theta, vendor_theta_year),
                "diff_vega": _signed_diff(own_vega, vendor_vega_per_1),
            }
        )
        if eng.name == "american_crr":
            n_crr += 1

    if counts is not None:
        counts.n_quotes = len(quotes)
        counts.n_priced = len(rows)
        counts.n_expired = n_expired
        counts.n_no_price = n_no_price
        counts.n_no_asof = n_no_asof
        counts.n_uninvertible = n_skipped
        counts.n_below_intrinsic = n_below_intrinsic
        counts.n_stale = n_stale
        counts.n_otm = n_otm

    if not rows:
        raise ChainError(
            "no contracts priced "
            f"(expired={n_expired} no_price={n_no_price} "
            f"uninvertible={n_skipped} stale={n_stale} otm={n_otm})"
        )
    return pa.Table.from_pylist(rows, schema=CHAIN_SCHEMA)


def latest_stamp_ns(
    dt: date,
    data_root: str | os.PathLike[str] | None = None,
    roots: tuple[str, ...] | None = None,
) -> int:
    """Newest file stamp (ns epoch) among the snapshot and forwards files.

    The CLI's default as-of. With ``asof_ns=None``, :func:`greeks_asof` prices
    each row at the quote's own stamp, which can be the trade time: T is then
    measured from the trade, and the stale-trade filter never fires. The newest
    stamp across both datasets reads exactly the files ``asof_ns=None`` would.
    See docs/decisions/traded-prices-only.md.

    ``roots`` keeps only files of the underlyings those roots trade on. A file
    name with no underlying label is always kept, because it may hold any root.
    The ``I:`` index prefix of sweep labels is dropped before matching.
    """
    wanted = None if roots is None else {root_underlying(root) for root in roots}
    newest: int | None = None
    for dataset in ("option_snapshots", "forwards"):
        by_underlying, _unstamped = files_by_underlying(dataset, dt, data_root)
        for label, path in by_underlying.items():
            if (
                wanted is not None
                and label is not None
                and label.removeprefix("I:") not in wanted
            ):
                continue
            # files_by_underlying only returns stamped names, so this parses.
            ms = int(path.stem.rsplit("-", 1)[1])
            newest = ms if newest is None else max(newest, ms)
    if newest is None:
        scope = "" if roots is None else f" (roots {','.join(roots)})"
        raise CatalogError(f"no stamped snapshot or forwards file for {dt}{scope}")
    return newest * 1_000_000


def main(argv: list[str] | None = None) -> int:
    """CLI: compute own IV and Greeks as-of a calendar date. Exit 1 on failure."""
    parser = argparse.ArgumentParser(
        prog="python -m pricing.from_market",
        description=(
            "Prove warehouse → own IV → own Greeks on SPY/SPX/SPXW/VIX/VIXW. "
            "Vendor snapshot greeks/IV are diagnostics (own − vendor diffs), "
            "never pricing inputs. Market price is last_trade_price else "
            "day_close (no NBBO on this tier)."
        ),
    )
    parser.add_argument("--date", required=True, help="partition date YYYY-MM-DD")
    parser.add_argument(
        "--asof-ns",
        type=int,
        default=None,
        help=(
            "as-of instant (ns epoch); default = the newest snapshot or "
            "forwards file stamp for --date, used for every row"
        ),
    )
    parser.add_argument(
        "--r",
        type=float,
        default=None,
        help="continuous risk-free rate; default = the landed Treasury "
             "curve (ingest.common.rates.rate_for). Pin a scalar to "
             "override, e.g. for reproducible canary diffs",
    )
    parser.add_argument(
        "--roots",
        default=",".join(ALLOWED_ROOTS),
        help="comma-separated OPRA roots (default " + ",".join(ALLOWED_ROOTS) + ")",
    )
    parser.add_argument(
        "--data-root",
        default=os.environ.get("DATA_ROOT", "/data/massive"),
    )
    parser.add_argument(
        "--output",
        default=None,
        help="write the result parquet here (PyArrow, no pandas)",
    )
    parser.add_argument(
        "--crr-steps",
        type=int,
        default=CHAIN_CRR_STEPS,
        help=f"CRR steps for American SPY (default {CHAIN_CRR_STEPS})",
    )
    parser.add_argument(
        "--spy-atm-pct",
        type=float,
        default=None,
        help=(
            "if set, American CRR only for SPY strikes within this fraction "
            "of the forward; the rest of SPY is European BSM"
        ),
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=None,
        help="cap American CRR rows; remaining American names are European BSM",
    )
    parser.add_argument(
        "--max-trade-age-min",
        type=float,
        default=DEFAULT_MAX_TRADE_AGE_MIN,
        help=(
            "skip last-priced rows whose trade is older than this many "
            f"minutes at the as-of (default {DEFAULT_MAX_TRADE_AGE_MIN:g}; "
            "0 disables the staleness filter)"
        ),
    )
    parser.add_argument(
        "--skip-uninvertible",
        action="store_true",
        help="omit rows whose last/close sits outside no-arbitrage bounds",
    )
    parser.add_argument(
        "--euro-iv",
        action="store_true",
        help=(
            "invert every row with European BSM, including American rows "
            "priced on the tree (the behaviour before the American solver)"
        ),
    )
    args = parser.parse_args(argv)

    try:
        roots = narrow_roots(tuple(args.roots.split(",")))
    except ValueError as exc:
        print(f"FAIL  roots  {exc}", file=sys.stderr)
        return 1

    dt = date.fromisoformat(args.date)
    uninvertible: Uninvertible = "skip" if args.skip_uninvertible else "raise"
    max_trade_age_ns = (
        None
        if args.max_trade_age_min <= 0
        else int(args.max_trade_age_min * 60 * 1e9)
    )
    try:
        asof_ns = (
            args.asof_ns if args.asof_ns is not None else latest_stamp_ns(dt, args.data_root, roots)
        )
        table = greeks_asof(
            dt,
            asof_ns=asof_ns,
            r=args.r,
            data_root=args.data_root,
            roots=roots,
            crr_steps=args.crr_steps,
            spy_american_moneyness=args.spy_atm_pct,
            uninvertible=uninvertible,
            max_rows=args.max_rows,
            max_trade_age_ns=max_trade_age_ns,
            european_iv=args.euro_iv,
        )
    except (CatalogError, SchemaError, ChainError, ValueError) as exc:
        print(f"FAIL  chain  {exc}", file=sys.stderr)
        return 1

    engines: dict[str, int] = {}
    for name in table["greeks_engine"].to_pylist():
        engines[str(name)] = engines.get(str(name), 0) + 1
    iv_engines: dict[str, int] = {}
    for name in table["iv_engine"].to_pylist():
        iv_engines[str(name)] = iv_engines.get(str(name), 0) + 1
    print(
        f"PASS  rows={table.num_rows}  engines={engines}  iv_engines={iv_engines}  "
        f"date={dt.isoformat()}  asof_ns={asof_ns}",
        file=sys.stderr,
    )
    if args.output:
        out = Path(args.output)
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(table, out)
        except OSError as exc:
            print(f"FAIL  output  {exc}", file=sys.stderr)
            return 1
        print(f"PASS  wrote {out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
