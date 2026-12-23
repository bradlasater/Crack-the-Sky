"""Daily canary: own IV/Greeks identities on the as-of chain.

The live test is **our math on new quotes**, not vendor-as-gospel. We always
invert own IV and compute own Greeks from the as-of snapshot
(:mod:`pricing.from_market`). Pass/fail is identity / self-consistency on
ATM names (``|K/F − 1| ≤ atm_pct``, default 5%):

* stored engine price reprices the input: ``market_price`` vs ``own_price``
  (CRR for American rows — an independent check; BSM for European rows).
  Sigma is inverted with that same engine, so the residual is solver
  tolerance, not a market-data check. The bands track ``CHAIN_CRR_STEPS``
  (issue #43).
* European put–call pairs: put–call parity on day-close quotes vs
  ``S e^{-qT} − K e^{-rT}`` (PCP is skipped when either leg carries a
  last-trade price, which may come from a different moment in the session
  than its pair), and a leg-input check (``gamma_pair`` / ``vega_pair``):
  gamma and vega are recomputed at one shared sigma from each leg's own
  S, T, r and q. That check fires only when the two legs carry different
  inputs; it cannot see a pricing error, because the shared sigma makes
  the two values equal by construction whenever the inputs agree.
* Stored pair greeks (report-only, see :data:`PAIR_GREEKS_GATE`): the
  stored ``own_gamma`` and ``own_vega`` of the call against the put. For
  European options with the same S, K, T, r and q, put–call parity
  ``C − P = S e^{-qT} − K e^{-rT}`` is linear in S and does not depend on
  sigma, so ``Γ_call = Γ_put`` and ``vega_call = vega_put`` at the same
  sigma, for any r and q. Both legs of a pair share one expiry, so they
  share T, the curve rate r and the forward-implied q (Black-76 rows have
  q = 0 on both). Each leg's stored greeks use that leg's own inverted
  sigma, so a mismatch means the two prices imply different vols (prints
  from different moments, a stale leg, a wrong forward) or the engine
  treats calls and puts differently. The result is written to the report
  as ``pair_greeks`` and logged, but does not yet count toward pass/fail.

Far-OTM ticks are not the trigger. The job FAILs when the median reprice
error exceeds its band, or when more than ``fail_frac`` of ATM names fail
identities: one bad print cannot fail the run, a broken engine does.

Vendor diffs are **diagnostic**. When vendor IV/greeks are present they are
unit-aligned (theta ``× 365``, vega ``× 100``) and written into the report.
Vendor drift FAILs only if there are at least ``min_compare`` ATM names with
vendor IV. Null vendor IV is **not** a FAIL: the report logs
``vendor_compare_skipped`` and the job still PASSes when identities hold.

Stale last prints (trade stamp older than ``--max-trade-age-min`` at the
as-of) are skipped before inversion and reported as ``stale`` in the report
counts; below-intrinsic rejects are reported as ``below_intrinsic`` inside
the ``uninvertible`` tally, so a jump in either is visible in the daily log
line without digging (issue #44).

The default as-of is 40 minutes after the close: 16:40 ET on a full session,
13:40 ET on a half day. With a fixed 16:40, every print on a half day is
hours old, so the stale filter drops the whole chain and the run FAILs with
"no contracts priced". That happened on 2026-11-27. Contracts that expire on
the half day settled at 13:00, so they are counted as ``expired``. Half days
come from ``_meta/holidays.json``, which keeps only current and future dates.
A later re-run of an old half day therefore needs ``--cutoff-et 13:40``, and
it still prices that day's expiries as live.

Off-ATM, the canary consumes the landed ``vol_surface`` SVI slice params
instead of refitting: for a fixed log-moneyness grid on the OTM halves
(``SURFACE_K_GRID``) at the slices nearest ``SURFACE_TARGET_DTE``, each point
is priced off the surface vol in the forward measure and inverted back with
the engine's own solver (:func:`pricing.iv.implied_vol`). Same philosophy as
the reprice identity: the residual is solver tolerance, banded by
``surface_vol_abs``. The checked session is the *previous* trading day: the
surface build lands session S's smile the next morning at 12:15, so the
17:00 canary for S would find no partition for S itself. A missing
``vol_surface`` partition is a *skip*, not a FAIL -- the scheduled build may
not have run on this box -- but a partition that exists and is empty,
unreadable, dated for another session, or cannot be repriced back to its own
vol is fail-loud: landed parameters the engine cannot reproduce are exactly
the drift this consumer exists for.

Still fail-loud for: no snapshots, schema errors, foreign roots, empty
allowlisted root, too few ATM names to test identities.

Run-time bounds
---------------
SPY CRR is limited with ``--spy-atm-pct`` (default 5%) and ``--max-rows``
(default 400, CRR rows only — not a global chain cap). Combined with
``--atm-pct``, only the ATM slice is inverted.
``--r`` defaults to ``DRIFT_CHECK_R``; with neither set, the rate comes from
the landed Treasury curve (:mod:`ingest.common.rates`), interpolated to each
contract's own maturity. There is no fallback rate: on a box where
``rates_sync`` has never run, every row fails to resolve a rate, is counted
as ``uninvertible`` and skipped, and the canary FAILs (no contracts priced).

Run: ``python -m pricing.drift_check [--date YYYY-MM-DD]``
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq

from ingest.common import config as _config
from ingest.common.cli import healthcheck_slug, ping
from ingest.common.landing import meta_path
from ingest.common.logging_utils import get_run_logger
from ingest.common.market_gate import (
    market_close_et,
    previous_trading_day,
    require_trading_day,
    today_et,
)
from marketdata.catalog import CatalogError, SchemaError
from marketdata.opra import ALLOWED_ROOTS
from marketdata.validate import narrow_roots
from pricing.bsm import greeks as bsm_greeks
from pricing.bsm import price as bsm_price
from pricing.conventions import CALENDAR_DAYS_PER_YEAR
from pricing.from_market import (
    CHAIN_CRR_STEPS,
    DEFAULT_MAX_TRADE_AGE_MIN,
    ChainCounts,
    ChainError,
    greeks_asof,
)
from pricing.iv import implied_vol
from pricing.surface import (
    DATASET as SURFACE_DATASET,
)
from pricing.surface import (
    SURFACE_ROOTS,
    Surface,
    SurfaceError,
)

JOB = "drift_check"
REPORT_NAME = "drift_check.json"
ET = ZoneInfo("America/New_York")

# Last snapshot at or before this clock time (EOD sweep is 16:35 ET).
DEFAULT_CUTOFF_ET = "16:40"
# The same cutoff measured from the close, so that it moves with an early one.
CUTOFF_AFTER_CLOSE = timedelta(minutes=40)
DEFAULT_ATM_PCT = 0.05
DEFAULT_SPY_ATM_PCT = 0.05
DEFAULT_MAX_ROWS = 400
DEFAULT_FAIL_FRAC = 0.25
DEFAULT_MIN_COMPARE = 20

# Vendor snapshot → our catalog units. Documented in the module docstring.
VENDOR_THETA_TO_YEAR = float(CALENDAR_DAYS_PER_YEAR)
VENDOR_VEGA_TO_PER_1 = 100.0

CORE_GREEKS: tuple[str, ...] = ("iv", "delta", "vega", "gamma", "theta")
PASS, FAIL = "PASS", "FAIL"

# The stored-greek pair check (call vs put own_gamma / own_vega) runs in
# report-only mode first: it is stricter than anything the canary checked
# before and could go red on real data, so the owner wants a week of reports
# before it can fail the job. While False, its hits are written to the
# report's ``pair_greeks`` block and the ``drift`` log line only. To make it
# gate, set this to True (or pass ``Thresholds(pair_greeks_gate=True)``):
# a pair that breaks either band then counts as an identity failure for both
# legs, exactly like a PCP break, and feeds the ``fail_frac`` rule.
PAIR_GREEKS_GATE = False

# Cap on the pair labels listed in the report, so a bad day cannot write a
# report the size of the chain.
PAIR_GREEKS_LIST_MAX = 10

# Off-ATM surface consumer: log-moneyness grid on the OTM halves the surface
# fits (puts below, calls above), at the slices nearest these DTE targets.
SURFACE_K_GRID: tuple[float, ...] = (-0.10, -0.05, 0.05, 0.10)
SURFACE_TARGET_DTE: tuple[int, ...] = (30, 90)


class DriftError(RuntimeError):
    """Raised when the canary trips, so the CLI exits 1."""


@dataclass(frozen=True, slots=True)
class Thresholds:
    """Abs + rel bands and the ATM-set fail rule (identities, then vendor)."""

    iv_abs: float = 0.04
    iv_rel: float = 0.25
    delta_abs: float = 0.08
    delta_rel: float = 0.30
    gamma_abs: float = 0.005
    gamma_rel: float = 0.75
    vega_abs: float = 25.0
    vega_rel: float = 0.50
    theta_abs: float = 150.0
    theta_rel: float = 0.60
    iv_median_abs: float = 0.04
    # Invert-then-reprice on the same engine: residual is solver tolerance.
    # American residual scales with CHAIN_CRR_STEPS (51); a tree-depth change
    # invalidates these. Measured 2026-09-01..04 at 51 steps: European median
    # ~3e-13 / max ~2e-10; American p90 ~2e-6 / max ~1e-5. reprice_rel is 0
    # so a large premium cannot widen the per-row envelope (issue #43).
    reprice_abs: float = 1e-3
    reprice_rel: float = 0.0
    reprice_median_abs: float = 1e-4
    # Used by both the leg-input check and the stored-greek pair check.
    gamma_pair_abs: float = 0.002
    gamma_pair_rel: float = 0.35
    vega_pair_abs: float = 10.0
    vega_pair_rel: float = 0.35
    pcp_abs: float = 1.0
    pcp_rel: float = 0.05
    # Off-ATM surface round-trip: the surface vol is priced and inverted back
    # with the same solver, so the residual is solver tolerance (xtol 1e-12),
    # not a market-data check -- the same philosophy as reprice_* (issue #43).
    surface_vol_abs: float = 1e-4
    fail_frac: float = DEFAULT_FAIL_FRAC
    min_compare: int = DEFAULT_MIN_COMPARE
    atm_pct: float = DEFAULT_ATM_PCT
    pair_greeks_gate: bool = PAIR_GREEKS_GATE


DEFAULT_THRESHOLDS = Thresholds()


@dataclass
class DriftReport:
    """One day's canary result (also the ``_meta/drift_check.json`` payload)."""

    date: str
    asof_ns: int | None
    cutoff_et: str
    r: float | None
    status: str
    failures: list[str] = field(default_factory=list)
    counts: dict[str, Any] = field(default_factory=dict)
    median_abs_iv: float | None = None
    median_abs_reprice: float | None = None
    frac_beyond: float | None = None
    frac_identity_beyond: float | None = None
    beyond_by_greek: dict[str, int] = field(default_factory=dict)
    beyond_by_identity: dict[str, int] = field(default_factory=dict)
    vendor_compare_skipped: bool = False
    surface_check: dict[str, Any] | None = None
    # Stored call-vs-put greek check; see PAIR_GREEKS_GATE. Keys: gating,
    # compared, gamma_beyond, vega_beyond, beyond_pairs (first
    # PAIR_GREEKS_LIST_MAX "root expiry strike" labels), and
    # max_rel_gamma_gap / max_rel_vega_gap (largest |call - put| / larger
    # value over the compared pairs, None when none were compared). The gaps
    # are there to calibrate the bands during the report-only period: at SPX
    # levels ATM gamma is ~1e-3, below gamma_pair_abs, so the gamma band
    # cannot fire there until it is retuned.
    pair_greeks: dict[str, Any] | None = None
    thresholds: dict[str, Any] = field(default_factory=dict)
    units: dict[str, Any] = field(default_factory=dict)
    spy_atm_pct: float | None = None
    max_rows: int | None = None
    max_trade_age_min: float | None = None
    generated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _opt(value: Any) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def align_vendor(row: Mapping[str, Any]) -> dict[str, float | None]:
    """Vendor snapshot greeks in **our** catalog units.

    theta: per calendar day → per year (``* 365``).
    vega:  per 1% vol → per 1.00 vol (``* 100``).
    IV / delta / gamma are already in the same units as ours.
    """
    theta = _opt(row.get("vendor_theta"))
    vega = _opt(row.get("vendor_vega"))
    return {
        "iv": _opt(row.get("vendor_iv")),
        "delta": _opt(row.get("vendor_delta")),
        "gamma": _opt(row.get("vendor_gamma")),
        "theta": None if theta is None else theta * VENDOR_THETA_TO_YEAR,
        "vega": None if vega is None else vega * VENDOR_VEGA_TO_PER_1,
    }


def _own(row: Mapping[str, Any], greek: str) -> float | None:
    key = "own_iv" if greek == "iv" else f"own_{greek}"
    return _opt(row.get(key))


def beyond_band(own: float, vendor: float, abs_thr: float, rel_thr: float) -> bool:
    """True when the aligned residual exceeds the abs/rel envelope."""
    err = abs(own - vendor)
    scale = max(abs(own), abs(vendor), 1e-12)
    return err > max(abs_thr, rel_thr * scale)


def is_atm(row: Mapping[str, Any], atm_pct: float) -> bool:
    fwd = _opt(row.get("F"))
    strike = _opt(row.get("strike"))
    if fwd is None or strike is None or fwd <= 0:
        return False
    # |K/F − 1| ≤ atm_pct. Compare in strike units so 1.05 F is inside a 5%
    # band in IEEE-754 (105/100 − 1 rounds above 0.05).
    return abs(strike - fwd) <= atm_pct * fwd


def _thr_for(thresholds: Thresholds, greek: str) -> tuple[float, float]:
    return {
        "iv": (thresholds.iv_abs, thresholds.iv_rel),
        "delta": (thresholds.delta_abs, thresholds.delta_rel),
        "gamma": (thresholds.gamma_abs, thresholds.gamma_rel),
        "vega": (thresholds.vega_abs, thresholds.vega_rel),
        "theta": (thresholds.theta_abs, thresholds.theta_rel),
    }[greek]


def _pair_key(row: Mapping[str, Any]) -> tuple[str, str, float] | None:
    root = row.get("root")
    expiry = row.get("expiry")
    strike = _opt(row.get("strike"))
    if root is None or expiry is None or strike is None:
        return None
    return (str(root), str(expiry), strike)


def _cp_side(row: Mapping[str, Any]) -> str | None:
    raw = row.get("call_put")
    if raw is None:
        return None
    token = str(raw).strip().lower()
    if token in ("call", "c"):
        return "call"
    if token in ("put", "p"):
        return "put"
    return None


def _is_european_row(row: Mapping[str, Any]) -> bool:
    """Pair identities apply to European names; American early exercise does not."""
    style = str(row.get("exercise_style") or "").strip().lower()
    engine = str(row.get("greeks_engine") or "").strip().lower()
    return not (style == "american" or engine.startswith("american"))


def atm_pairs(
    rows: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Pair ATM calls and puts that share root, expiry, and strike."""
    buckets: dict[tuple[str, str, float], dict[str, dict[str, Any]]] = {}
    for rec in rows:
        key = _pair_key(rec)
        side = _cp_side(rec)
        if key is None or side is None:
            continue
        buckets.setdefault(key, {})[side] = rec
    return [
        (sides["call"], sides["put"])
        for sides in buckets.values()
        if "call" in sides and "put" in sides
    ]


def _bsm_gamma_vega(
    row: Mapping[str, Any], sigma: float
) -> tuple[float, float] | None:
    """BSM gamma and vega at *sigma* for *row*'s market inputs.

    Returns ``None`` when any required input is missing or non-positive.
    Gamma and vega are independent of the call/put flag, so the same value
    is returned regardless of which side the row represents. This is why
    the leg-input check built on it can only see legs whose S, T, r or q
    differ; the stored-greek check in :func:`evaluate_drift` is the one
    that sees the prices.
    """
    spot = _opt(row.get("S"))
    strike = _opt(row.get("strike"))
    tte = _opt(row.get("T"))
    rate = _opt(row.get("r"))
    cp = _cp_side(row)
    if None in (spot, strike, tte, rate, cp):
        return None
    if spot <= 0 or strike <= 0 or tte <= 0 or sigma <= 0:
        return None
    q = _opt(row.get("q"))
    if q is None:
        q = 0.0
    try:
        g = bsm_greeks(spot, strike, tte, rate, sigma, cp, q=q)
        return float(g.gamma), float(g.vega)
    except (ValueError, KeyError):
        return None


def _stored_pair_greeks_beyond(
    call: Mapping[str, Any],
    put: Mapping[str, Any],
    thresholds: Thresholds,
    tally: dict[str, Any],
) -> bool:
    """Compare the call's stored own_gamma/own_vega with the put's.

    Updates ``tally`` (the report's ``pair_greeks`` block) and returns True
    when either greek is outside its pair band. A pair with a missing value
    on either leg is not compared.
    """
    gamma_c, gamma_p = _opt(call.get("own_gamma")), _opt(put.get("own_gamma"))
    vega_c, vega_p = _opt(call.get("own_vega")), _opt(put.get("own_vega"))
    if gamma_c is None or gamma_p is None or vega_c is None or vega_p is None:
        return False
    tally["compared"] += 1
    gamma_hit = beyond_band(
        gamma_c, gamma_p, thresholds.gamma_pair_abs, thresholds.gamma_pair_rel
    )
    vega_hit = beyond_band(
        vega_c, vega_p, thresholds.vega_pair_abs, thresholds.vega_pair_rel
    )
    tally["gamma_beyond"] += int(gamma_hit)
    tally["vega_beyond"] += int(vega_hit)
    for name, a, b in (("max_rel_gamma_gap", gamma_c, gamma_p), ("max_rel_vega_gap", vega_c, vega_p)):
        gap = abs(a - b) / max(abs(a), abs(b), 1e-12)
        if tally[name] is None or gap > tally[name]:
            tally[name] = gap
    if (gamma_hit or vega_hit) and len(tally["beyond_pairs"]) < PAIR_GREEKS_LIST_MAX:
        key = _pair_key(call)
        if key is not None:
            tally["beyond_pairs"].append(f"{key[0]} {key[1]} {key[2]:g}")
    return gamma_hit or vega_hit


def _pcp_rhs(row: Mapping[str, Any]) -> float | None:
    """``S e^{-qT} - K e^{-rT}`` (put-call parity right-hand side)."""
    spot = _opt(row.get("S"))
    strike = _opt(row.get("strike"))
    tte = _opt(row.get("T"))
    rate = _opt(row.get("r"))
    if None in (spot, strike, tte, rate):
        return None
    q = _opt(row.get("q"))
    if q is None:
        q = 0.0
    return spot * math.exp(-q * tte) - strike * math.exp(-rate * tte)


@dataclass
class SurfaceCheck:
    """Off-ATM round-trip of the landed SVI surface through the engine.

    ``skipped`` means no ``vol_surface`` partition exists for the date (the
    scheduled build may predate this check or not have run on this box) and
    is not a FAIL. Anything in ``failures`` is: the data was there and the
    engine could not reproduce it.
    """

    skipped: bool = False
    date: str = ""
    roots: list[str] = field(default_factory=list)
    slices: int = 0
    points: int = 0
    max_abs_vol: float | None = None
    failures: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _grid_slices(surface: Surface, target_dte: tuple[int, ...]) -> list[Any]:
    """The fitted slices nearest each DTE target, deduplicated."""
    chosen: list[Any] = []
    for target in target_dte:
        nearest = min(surface.slices, key=lambda s: abs(s.dte - target))
        if nearest not in chosen:
            chosen.append(nearest)
    return chosen


def check_offatm_surface(
    dt: date,
    *,
    data_root: str | os.PathLike[str] | None,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
    k_grid: tuple[float, ...] = SURFACE_K_GRID,
    target_dte: tuple[int, ...] = SURFACE_TARGET_DTE,
) -> SurfaceCheck:
    """Reprice off-ATM grid points from the landed surface and invert them back.

    ``dt`` is the *surface session*, not the canary date: the scheduled
    surface build lands session S's smile the next morning, so the canary
    checks the previous trading day's partition (see :func:`run_drift`).

    Each grid point is priced off the slice's SVI vol in the forward measure
    (the convention the fit itself inverts under, ``term_structure._invert``)
    and inverted back with :func:`pricing.iv.implied_vol`; the residual is
    banded by ``thresholds.surface_vol_abs``. Only a *missing* partition
    directory skips; a partition that exists but is empty, unreadable, dated
    for another session, fails the calendar guard, or reprices outside the
    band → failures.
    """
    root = Path(data_root) if data_root is not None else Path(_config.DEFAULT_DATA_ROOT)
    result = SurfaceCheck(date=dt.isoformat())
    part = root / "clean" / SURFACE_DATASET / f"dt={dt.isoformat()}"
    if not part.is_dir():
        result.skipped = True
        return result
    paths = sorted(part.glob("*.parquet"))
    if not paths:
        # An existing-but-empty directory is an interrupted or corrupted
        # write, not "the build has not reached this box" -- fail loud.
        result.failures.append(
            f"{SURFACE_DATASET} partition for {dt} exists but holds no parquet files"
        )
        return result
    rows: list[dict[str, Any]] = []
    try:
        for path in paths:
            rows.extend(pq.read_table(path).to_pylist())
    except (OSError, ValueError) as exc:
        result.failures.append(f"unreadable {SURFACE_DATASET} partition for {dt}: {exc}")
        return result
    by_root: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        underlying = str(row.get("underlying"))
        if underlying in SURFACE_ROOTS:
            by_root.setdefault(underlying, []).append(row)
    if not by_root:
        result.failures.append(
            f"{SURFACE_DATASET} partition for {dt} has no {list(SURFACE_ROOTS)} rows"
        )
        return result
    want = dt.isoformat()
    for underlying in sorted(by_root):
        root_rows = by_root[underlying]
        # Same guard as surface.load_surface: a file misplaced under another
        # dt= directory must not be reconstructed and answer as this session.
        row_dates = {str(r.get("date"))[:10] for r in root_rows}
        if row_dates != {want}:
            result.failures.append(
                f"{underlying}: {SURFACE_DATASET} rows in dt={want} have "
                f"date={sorted(row_dates)}"
            )
            continue
        try:
            surface = Surface.from_rows(root_rows)
        except (SurfaceError, KeyError, TypeError, ValueError, OverflowError) as exc:
            # from_rows raises SurfaceError for its own guards, but malformed
            # rows (missing/invalid columns) surface as plain KeyError /
            # TypeError / ValueError; those are corrupt landed data too and
            # belong in the report, not in main's unhandled-exception path.
            result.failures.append(f"{underlying}: {type(exc).__name__}: {exc}")
            continue
        result.roots.append(underlying)
        slices = _grid_slices(surface, target_dte)
        result.slices += len(slices)
        for s in slices:
            for k in k_grid:
                # Outside the quoted strikes the smile is extrapolation the
                # fit's own guards do not cover; only fitted range is checked.
                if not (s.k_min <= k <= s.k_max):
                    continue
                strike = s.forward * math.exp(k)
                cp = "call" if k > 0 else "put"
                try:
                    vol = s.vol(strike)
                    px = float(bsm_price(s.forward, strike, s.t_years, s.rate, vol, cp, F=s.forward))
                    back = float(implied_vol(px, s.forward, strike, s.t_years, s.rate, cp, F=s.forward))
                except (ValueError, OverflowError) as exc:
                    result.failures.append(
                        f"{underlying} {s.expiration_date} k={k:+.2f}: surface point "
                        f"not evaluable by the engine ({exc})"
                    )
                    continue
                err = abs(back - vol)
                result.points += 1
                if result.max_abs_vol is None or err > result.max_abs_vol:
                    result.max_abs_vol = err
                if err > thresholds.surface_vol_abs:
                    result.failures.append(
                        f"{underlying} {s.expiration_date} k={k:+.2f}: |Δσ|={err:.3e} "
                        f"exceeds {thresholds.surface_vol_abs:.3e} "
                        f"(surface vol {vol:.4f} vs engine {back:.4f})"
                    )
    if result.points == 0 and not result.failures:
        result.failures.append(
            f"no off-ATM grid points inside any fitted k-range for {dt}"
        )
    return result

def evaluate_drift(
    table: pa.Table,
    *,
    counts: ChainCounts | None = None,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
    dt: date,
    asof_ns: int | None,
    cutoff_et: str = DEFAULT_CUTOFF_ET,
    r: float | None,
    spy_atm_pct: float | None = None,
    max_rows: int | None = None,
    max_trade_age_min: float | None = None,
) -> DriftReport:
    """ATM identity checks (pass/fail) plus optional vendor diagnostics."""
    rows = table.to_pylist()
    atm = [rec for rec in rows if is_atm(rec, thresholds.atm_pct)]
    vendor_atm = [rec for rec in atm if _opt(rec.get("vendor_iv")) is not None]
    n_no_vendor = len(atm) - len(vendor_atm)

    failures: list[str] = []
    beyond_by_identity = {"reprice": 0, "gamma_pair": 0, "vega_pair": 0, "pcp": 0}
    beyond_by_greek = dict.fromkeys(CORE_GREEKS, 0)

    pairs = atm_pairs(atm)
    n_euro_pairs = 0
    pair_failed: set[int] = set()
    pair_greeks: dict[str, Any] = {
        "gating": bool(thresholds.pair_greeks_gate),
        "compared": 0,
        "gamma_beyond": 0,
        "vega_beyond": 0,
        "beyond_pairs": [],
        "max_rel_gamma_gap": None,
        "max_rel_vega_gap": None,
    }
    for call, put in pairs:
        if not (_is_european_row(call) and _is_european_row(put)):
            continue
        n_euro_pairs += 1
        hit = False
        if _stored_pair_greeks_beyond(call, put, thresholds, pair_greeks):
            hit = bool(thresholds.pair_greeks_gate)
        # Leg-input check: one sigma for both legs, each leg's own S, T, r, q.
        iv_c, iv_p = _own(call, "iv"), _own(put, "iv")
        if iv_c is not None and iv_p is not None:
            sigma_shared = (iv_c + iv_p) / 2.0
            gv_c = _bsm_gamma_vega(call, sigma_shared)
            gv_p = _bsm_gamma_vega(put, sigma_shared)
        else:
            gv_c = gv_p = None
        gamma_c = gv_c[0] if gv_c is not None else None
        gamma_p = gv_p[0] if gv_p is not None else None
        if (
            gamma_c is not None
            and gamma_p is not None
            and beyond_band(
                gamma_c, gamma_p, thresholds.gamma_pair_abs, thresholds.gamma_pair_rel
            )
        ):
            beyond_by_identity["gamma_pair"] += 1
            hit = True
        vega_c = gv_c[1] if gv_c is not None else None
        vega_p = gv_p[1] if gv_p is not None else None
        if (
            vega_c is not None
            and vega_p is not None
            and beyond_band(
                vega_c, vega_p, thresholds.vega_pair_abs, thresholds.vega_pair_rel
            )
        ):
            beyond_by_identity["vega_pair"] += 1
            hit = True
        # PCP requires contemporaneous prices; skip when either leg uses a
        # last-trade price that may be from a different moment in the session.
        call_src = call.get("price_source")
        put_src = put.get("price_source")
        if call_src == "close" and put_src == "close":
            call_px = _opt(call.get("market_price"))
            put_px = _opt(put.get("market_price"))
            rhs = _pcp_rhs(call)
            if (
                call_px is not None
                and put_px is not None
                and rhs is not None
                and beyond_band(
                    call_px - put_px, rhs, thresholds.pcp_abs, thresholds.pcp_rel
                )
            ):
                beyond_by_identity["pcp"] += 1
                hit = True
        if hit:
            pair_failed.add(id(call))
            pair_failed.add(id(put))

    reprice_abs: list[float] = []
    n_identity_beyond = 0
    for rec in atm:
        hit = id(rec) in pair_failed
        # Use the stored engine output (CRR for American rows, BSM for European)
        # rather than re-inverting via BSM, so American/CRR rows are validated
        # through their actual code path.
        model = _opt(rec.get("own_price"))
        mkt = _opt(rec.get("market_price"))
        if model is None or mkt is None:
            beyond_by_identity["reprice"] += 1
            hit = True
        else:
            reprice_abs.append(abs(model - mkt))
            if beyond_band(model, mkt, thresholds.reprice_abs, thresholds.reprice_rel):
                beyond_by_identity["reprice"] += 1
                hit = True
        if hit:
            n_identity_beyond += 1

    median_reprice = _median(reprice_abs) if reprice_abs else None
    frac_identity = (n_identity_beyond / len(atm)) if atm else None

    if len(atm) < thresholds.min_compare:
        failures.append(
            f"only {len(atm)} ATM names to test identities "
            f"(need ≥ {thresholds.min_compare})"
        )
    if (
        median_reprice is not None
        and median_reprice > thresholds.reprice_median_abs
    ):
        failures.append(
            f"median |price − own_price|={median_reprice:.3e} exceeds "
            f"{thresholds.reprice_median_abs:.3e}"
        )
    if frac_identity is not None and frac_identity > thresholds.fail_frac:
        failures.append(
            f"{n_identity_beyond}/{len(atm)} ATM names fail identities "
            f"({frac_identity:.0%} > {thresholds.fail_frac:.0%})"
        )

    iv_abs: list[float] = []
    n_vendor_beyond = 0
    for rec in vendor_atm:
        aligned = align_vendor(rec)
        hit = False
        own_iv = _own(rec, "iv")
        vend_iv = aligned["iv"]
        if own_iv is not None and vend_iv is not None:
            iv_abs.append(abs(own_iv - vend_iv))
        for greek in CORE_GREEKS:
            own = _own(rec, greek)
            vend = aligned[greek]
            if own is None or vend is None:
                continue
            abs_thr, rel_thr = _thr_for(thresholds, greek)
            if beyond_band(own, vend, abs_thr, rel_thr):
                beyond_by_greek[greek] += 1
                hit = True
        if hit:
            n_vendor_beyond += 1

    median_iv = _median(iv_abs) if iv_abs else None
    frac_vendor = (n_vendor_beyond / len(vendor_atm)) if vendor_atm else None
    vendor_compare_skipped = len(vendor_atm) < thresholds.min_compare
    if not vendor_compare_skipped:
        if median_iv is not None and median_iv > thresholds.iv_median_abs:
            failures.append(
                f"median |ΔIV|={median_iv:.4f} exceeds {thresholds.iv_median_abs}"
            )
        if frac_vendor is not None and frac_vendor > thresholds.fail_frac:
            failures.append(
                f"{n_vendor_beyond}/{len(vendor_atm)} vendor ATM names beyond band "
                f"({frac_vendor:.0%} > {thresholds.fail_frac:.0%})"
            )

    chain_counts = {
        "quotes": counts.n_quotes if counts else None,
        "priced": counts.n_priced if counts else table.num_rows,
        "expired": counts.n_expired if counts else None,
        "no_price": counts.n_no_price if counts else None,
        "uninvertible": counts.n_uninvertible if counts else None,
        "below_intrinsic": counts.n_below_intrinsic if counts else None,
        "stale": counts.n_stale if counts else None,
        "otm": counts.n_otm if counts else None,
        "atm_compared": len(atm),
        "atm_pairs": n_euro_pairs,
        "no_vendor_iv": n_no_vendor,
        "vendor_compared": len(vendor_atm),
        "identity_beyond": n_identity_beyond,
        "beyond_band": n_vendor_beyond,
    }
    status = FAIL if failures else PASS
    return DriftReport(
        date=dt.isoformat(),
        asof_ns=asof_ns,
        cutoff_et=cutoff_et,
        r=r,
        status=status,
        failures=failures,
        counts=chain_counts,
        median_abs_iv=median_iv,
        median_abs_reprice=median_reprice,
        frac_beyond=frac_vendor,
        frac_identity_beyond=frac_identity,
        beyond_by_greek=beyond_by_greek,
        beyond_by_identity=beyond_by_identity,
        vendor_compare_skipped=vendor_compare_skipped,
        pair_greeks=pair_greeks,
        thresholds=asdict(thresholds),
        units={
            "own": {"vega": "per_1.00", "theta": "per_year"},
            "vendor": {"vega": "per_1pct", "theta": "per_calendar_day"},
            "compare": {
                "vega": f"vendor_vega * {VENDOR_VEGA_TO_PER_1:g}",
                "theta": f"vendor_theta * {VENDOR_THETA_TO_YEAR:g}",
                "iv": "decimal (no conversion)",
                "delta": "spot (no conversion)",
                "gamma": "spot (no conversion)",
            },
            "identities": {
                "reprice": "market_price vs own_price (CRR for American, BSM for European)",
                "pairs": "european PCP; gamma_pair/vega_pair = one-sigma "
                         "check of the legs' S, T, r, q",
                "pair_greeks": "stored own_gamma/own_vega, call vs put "
                               "(report-only unless thresholds.pair_greeks_gate)",
            },
        },
        spy_atm_pct=spy_atm_pct,
        max_rows=max_rows,
        max_trade_age_min=max_trade_age_min,
        generated_at=datetime.now(ET).isoformat(timespec="seconds"),
    )


def default_cutoff_et(
    dt: date, data_root: str | os.PathLike[str] | None = None
) -> str:
    """``HH:MM`` ET cutoff for ``dt``: 16:40, or 13:40 on an early close."""
    return (market_close_et(dt, data_root) + CUTOFF_AFTER_CLOSE).strftime("%H:%M")


def cutoff_asof_ns(dt: date, cutoff_et: str = DEFAULT_CUTOFF_ET) -> int:
    """Epoch-ns of ``cutoff_et`` (HH:MM) on ``dt`` in America/New_York."""
    parts = cutoff_et.split(":")
    if len(parts) != 2:
        raise DriftError(f"cutoff-et must be HH:MM, got {cutoff_et!r}")
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise DriftError(f"cutoff-et must be HH:MM, got {cutoff_et!r}") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise DriftError(f"cutoff-et out of range: {cutoff_et!r}")
    instant = datetime(dt.year, dt.month, dt.day, hour, minute, tzinfo=ET)
    return int(instant.timestamp() * 1e9)


def _render(report: DriftReport) -> str:
    vendor_note = (
        "vendor_compare_skipped"
        if report.vendor_compare_skipped
        else f"median_|ΔIV|={report.median_abs_iv}"
    )
    surface_note = None
    if report.surface_check is not None:
        sc = report.surface_check
        surface_note = (
            f"surface_compare_skipped (no vol_surface for {sc.get('date')})"
            if sc.get("skipped")
            else f"surface {sc.get('date')} max_|Δσ|={sc.get('max_abs_vol')}  "
                 f"points={sc.get('points')}  slices={sc.get('slices')}  "
                 f"roots={sc.get('roots')}"
        )
    lines = [
        f"drift_check -- {report.date}  asof_ns={report.asof_ns}  "
        f"cutoff_et={report.cutoff_et} ET",
        "-" * 72,
        f"{report.status:<5} identities median_|price−own_price|={report.median_abs_reprice}  "
        f"frac_identity={report.frac_identity_beyond}  "
        f"atm={report.counts.get('atm_compared')}  "
        f"pairs={report.counts.get('atm_pairs')}",
        f"      {vendor_note}  frac_vendor={report.frac_beyond}  "
        f"vendor_atm={report.counts.get('vendor_compared')}",
        f"      priced={report.counts.get('priced')}  "
        f"expired={report.counts.get('expired')}  "
        f"no_price={report.counts.get('no_price')}  "
        f"uninvertible={report.counts.get('uninvertible')}  "
        f"below_intrinsic={report.counts.get('below_intrinsic')}  "
        f"stale={report.counts.get('stale')}  "
        f"otm={report.counts.get('otm')}",
        f"      beyond_by_identity={report.beyond_by_identity}",
        f"      pair_greeks={report.pair_greeks}",
        f"      beyond_by_greek={report.beyond_by_greek}",
        f"      units: vendor theta * {VENDOR_THETA_TO_YEAR:g} (day→year), "
        f"vendor vega * {VENDOR_VEGA_TO_PER_1:g} (1%→1.00)",
    ]
    if surface_note is not None:
        lines.append(f"      {surface_note}")
    for msg in report.failures:
        lines.append(f"FAIL  {msg}")
    lines.append("-" * 72)
    return "\n".join(lines)


def _dotenv() -> dict[str, str]:
    # Resolved through the module rather than bound at import time. A direct
    # ``from ... import _parse_env_file`` alias cannot be patched by the test
    # harness -- the name is captured before any fixture runs -- so the
    # credential scrubbing in tests/conftest.py silently did not cover this
    # job, and it is the one that pings on every run.
    return _config._parse_env_file(Path(".env"))


def _get(name: str, default: str | None = None, file_vals: Mapping[str, str] | None = None) -> str | None:
    if name in os.environ:
        return os.environ[name]
    if file_vals and name in file_vals:
        return file_vals[name]
    return default


def default_r(file_vals: Mapping[str, str] | None = None) -> float | None:
    """Explicit DRIFT_CHECK_R, else None so the Treasury curve is used.

    Returning None rather than a constant is the point: the curve is the
    whole reason the rates warehouse exists, and a constant here would keep
    the scheduled canary pricing at one rate no matter what the short end
    is doing. There is no fallback rate when no curve has been landed: each row
    then fails to resolve a rate and is skipped as uninvertible, and the run
    FAILs with no contracts priced. That is deliberate, since a silently
    substituted rate is invisible in every IV.
    """
    raw = _get("DRIFT_CHECK_R", None, file_vals)
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise DriftError(f"DRIFT_CHECK_R is not a float: {raw!r}") from exc
    if not math.isfinite(value):
        raise DriftError(f"non-finite DRIFT_CHECK_R: {raw!r}")
    return value


def _hc_target(file_vals: Mapping[str, str] | None = None) -> tuple[str | None, bool]:
    key = _get("HEALTHCHECKS_PING_KEY", None, file_vals)
    base = (_get("HEALTHCHECKS_BASE", "https://hc-ping.com", file_vals) or "https://hc-ping.com").rstrip(
        "/"
    )
    if key:
        return f"{base}/{key}/{healthcheck_slug(JOB)}", True
    # No shared-URL fallback: HEALTHCHECKS_PING_URL is rejected repo-wide
    # (see Settings.load), so monitoring is simply off without a ping key.
    return None, False


def _webhook_body(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Slack incoming webhooks need ``text``; other endpoints get the report JSON."""
    if "hooks.slack.com" in url:
        status = payload.get("status", FAIL)
        date_s = payload.get("date", "")
        lines = [f"{status} drift_check {date_s}".strip()]
        for msg in payload.get("failures") or []:
            lines.append(str(msg))
        return {"text": "\n".join(lines)}
    return payload


def _post_webhook(url: str, payload: dict[str, Any]) -> None:
    """Best-effort POST of the FAIL report. Never raises."""
    try:
        data = json.dumps(_webhook_body(url, payload), default=str).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=5):
            pass
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        print(f"warning: drift webhook failed: {exc}", file=sys.stderr)


def run_drift(
    dt: date,
    *,
    r: float | None,
    data_root: str | os.PathLike[str] | None,
    asof_ns: int | None = None,
    cutoff_et: str | None = None,
    roots: tuple[str, ...] = ALLOWED_ROOTS,
    crr_steps: int = CHAIN_CRR_STEPS,
    spy_atm_pct: float | None = DEFAULT_SPY_ATM_PCT,
    atm_pct: float = DEFAULT_ATM_PCT,
    max_rows: int | None = DEFAULT_MAX_ROWS,
    max_trade_age_min: float | None = DEFAULT_MAX_TRADE_AGE_MIN,
    uninvertible: str = "skip",
    thresholds: Thresholds | None = None,
    european_iv: bool = False,
    surface_date: date | None = None,
) -> DriftReport:
    """Load as-of chain, run identity checks, attach vendor diagnostics.

    ``cutoff_et=None`` means :func:`default_cutoff_et` for ``dt``.

    ``surface_date`` is the session whose landed ``vol_surface`` the off-ATM
    check reads. Default: the previous trading day -- the surface build runs
    12:15 for the prior session, so session ``dt``'s own partition does not
    exist yet when the 17:00 canary fires; T-1 is the latest the schedule can
    have landed.
    """
    thr = thresholds or DEFAULT_THRESHOLDS
    if thresholds is None or thresholds.atm_pct != atm_pct:
        thr = Thresholds(**{**asdict(thr), "atm_pct": atm_pct})
    if cutoff_et is None:
        cutoff_et = default_cutoff_et(dt, data_root)
    if asof_ns is None:
        asof_ns = cutoff_asof_ns(dt, cutoff_et)
    max_trade_age_ns = (
        None
        if max_trade_age_min is None or max_trade_age_min <= 0
        else int(max_trade_age_min * 60 * 1e9)
    )
    counts = ChainCounts()
    table = greeks_asof(
        dt,
        asof_ns,
        r=r,
        data_root=data_root,
        roots=roots,
        crr_steps=crr_steps,
        spy_american_moneyness=spy_atm_pct,
        moneyness=atm_pct,
        uninvertible=uninvertible,  # type: ignore[arg-type]
        max_rows=max_rows,
        max_trade_age_ns=max_trade_age_ns,
        counts=counts,
        european_iv=european_iv,
        session_close_ns=int(market_close_et(dt, data_root).timestamp() * 1e9),
    )
    report = evaluate_drift(
        table,
        counts=counts,
        thresholds=thr,
        dt=dt,
        asof_ns=asof_ns,
        cutoff_et=cutoff_et,
        r=r,
        spy_atm_pct=spy_atm_pct,
        max_rows=max_rows,
        max_trade_age_min=max_trade_age_min,
    )
    if surface_date is None:
        surface_date = previous_trading_day(dt, data_root)
    surface = check_offatm_surface(surface_date, data_root=data_root, thresholds=thr)
    report.surface_check = surface.to_dict()
    if surface.failures:
        report.failures.extend(f"surface: {f}" for f in surface.failures)
        report.status = FAIL
    return report


def _write_report(report: DriftReport, data_root: str | os.PathLike[str] | None) -> Path:
    path = meta_path(REPORT_NAME, data_root=data_root)
    path.write_text(json.dumps(report.to_dict(), indent=2, default=str) + "\n", encoding="utf-8")
    return path


def _alert_fail(
    report: dict[str, Any],
    *,
    file_vals: Mapping[str, str] | None,
    ping_url: str | None,
    autocreate: bool,
) -> None:
    ping(ping_url, "/fail", autocreate, body=json.dumps(report, default=str)[:10000])
    webhook = _get("DRIFT_ALERT_WEBHOOK", None, file_vals)
    if webhook:
        _post_webhook(webhook, report)


def _iso_date(value: str) -> date:
    """argparse ``type=`` for --date: exit 2 with a usage message, not a bare
    traceback after the /start ping that never happened."""
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid --date, want YYYY-MM-DD: {value!r}"
        ) from exc


def main(argv: list[str] | None = None) -> int:
    """CLI: exit 0 on PASS, 1 on identity/vendor/data failure. Exit 0 on holidays."""
    file_vals = _dotenv()
    parser = argparse.ArgumentParser(
        prog="python -m pricing.drift_check",
        description=(
            "Daily identity canary on own IV/Greeks from the as-of chain. "
            "Vendor diffs are diagnostic when present; null vendor IV is not "
            "a FAIL. Exits 1 when identities break or data is missing."
        ),
    )
    parser.add_argument("--date", type=_iso_date, default=None, help="partition date YYYY-MM-DD (default: today ET)")
    parser.add_argument(
        "--asof-ns",
        type=int,
        default=None,
        help="as-of instant (ns epoch); default = last snapshot at or before --cutoff-et",
    )
    parser.add_argument(
        "--cutoff-et",
        default=None,
        help=(
            "HH:MM America/New_York; last file at or before this clock "
            f"(default: 40 minutes after the close, so {DEFAULT_CUTOFF_ET}, "
            "or 13:40 on an early close)"
        ),
    )
    parser.add_argument(
        "--r",
        type=float,
        default=None,
        help="continuous risk-free rate; default DRIFT_CHECK_R, else the "
             "landed Treasury curve interpolated to each contract's maturity",
    )
    parser.add_argument("--roots", default=",".join(ALLOWED_ROOTS))
    parser.add_argument(
        "--data-root",
        default=None,
        help="warehouse root (default DATA_ROOT or /data/massive)",
    )
    parser.add_argument("--crr-steps", type=int, default=CHAIN_CRR_STEPS)
    parser.add_argument(
        "--spy-atm-pct",
        type=float,
        default=DEFAULT_SPY_ATM_PCT,
        help="American CRR only for SPY strikes within this fraction of F; rest is European",
    )
    parser.add_argument(
        "--atm-pct",
        type=float,
        default=DEFAULT_ATM_PCT,
        help="price and compare only |K/F-1| ≤ this (default 0.05)",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=DEFAULT_MAX_ROWS,
        help=f"cap American CRR rows (default {DEFAULT_MAX_ROWS}; not a global row cap)",
    )
    parser.add_argument(
        "--max-trade-age-min",
        type=float,
        default=DEFAULT_MAX_TRADE_AGE_MIN,
        help=(
            "skip last-priced rows whose trade is older than this many minutes "
            f"at the as-of (default {DEFAULT_MAX_TRADE_AGE_MIN:g}; 0 disables). "
            "Stale prints are skipped, not repriced off day_close."
        ),
    )
    parser.add_argument(
        "--min-compare",
        type=int,
        default=DEFAULT_MIN_COMPARE,
        help=(
            "min ATM names for identity tests; also the min vendor-comparable "
            "ATM names before vendor drift can FAIL"
        ),
    )
    parser.add_argument("--fail-frac", type=float, default=DEFAULT_FAIL_FRAC)
    parser.add_argument("--iv-median-abs", type=float, default=DEFAULT_THRESHOLDS.iv_median_abs)
    parser.add_argument("--force", action="store_true", help="run even on closed days")
    parser.add_argument("--dry-run", action="store_true", help="do not write _meta/drift_check.json")
    parser.set_defaults(uninvertible="skip")
    parser.add_argument(
        "--skip-uninvertible",
        dest="uninvertible",
        action="store_const",
        const="skip",
        help="omit uninvertible / missing-forward rows (default)",
    )
    parser.add_argument(
        "--raise-uninvertible",
        dest="uninvertible",
        action="store_const",
        const="raise",
        help="fail loud on the first uninvertible row",
    )
    parser.add_argument(
        "--euro-iv",
        action="store_true",
        help=(
            "invert American rows with European BSM as well, reproducing the "
            "canary's behaviour from before the American solver; for A/B only"
        ),
    )
    args = parser.parse_args(argv)

    data_root = args.data_root or _get("DATA_ROOT", "/data/massive", file_vals)
    log_root = _get("LOG_ROOT", None, file_vals) or str(Path(data_root) / "logs")
    dt = args.date if args.date is not None else today_et()

    logger = get_run_logger(JOB, dt, log_root=log_root)
    ping_url, autocreate = _hc_target(file_vals)
    ping(ping_url, "/start", autocreate)
    # ``cli.run_job`` guarantees exactly one terminal event and one terminal
    # ping per run. This job does not go through it, and the exception
    # taxonomy caught below is narrow: on 2026-09-01 the 17:00 scheduled run logged
    # ``job_start`` and then nothing at all -- no job_end, no job_error, no
    # ping -- because whatever ended it was outside that taxonomy. A canary
    # that can die without saying so is not a canary, so every exit path from
    # here on is accounted for, including the ones nobody enumerated.
    #
    # Config validation is inside the guard, not before it: a bad
    # DRIFT_CHECK_R or --roots used to return 1 before the logger or the
    # /start ping existed, so the run that never happened looked identical to
    # a run that was never scheduled.
    sent_terminal = False
    try:
        r = float(args.r) if args.r is not None else default_r(file_vals)
        roots = narrow_roots(tuple(args.roots.split(",")))
        if not args.force:
            try:
                require_trading_day(dt, force=False, data_root=data_root)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
                if code == 0:
                    logger.log("job_end", job=JOB, skipped="not_a_trading_day", date=dt.isoformat())
                    sent_terminal = True
                    ping(ping_url, "", autocreate, body=f"{JOB} skipped (not a trading day)")
                    return 0
                raise
        cutoff_et = args.cutoff_et
        if cutoff_et is None:
            cutoff_et = default_cutoff_et(dt, data_root)

        logger.log(
            "job_start",
            job=JOB,
            date=dt.isoformat(),
            r=r,
            cutoff_et=cutoff_et,
            spy_atm_pct=args.spy_atm_pct,
            atm_pct=args.atm_pct,
            max_rows=args.max_rows,
            max_trade_age_min=args.max_trade_age_min,
        )
        report = run_drift(
            dt,
            r=r,
            data_root=data_root,
            asof_ns=args.asof_ns,
            cutoff_et=cutoff_et,
            roots=roots,
            crr_steps=args.crr_steps,
            spy_atm_pct=args.spy_atm_pct,
            atm_pct=args.atm_pct,
            max_rows=args.max_rows,
            max_trade_age_min=args.max_trade_age_min,
            uninvertible=args.uninvertible,
            european_iv=args.euro_iv,
            thresholds=Thresholds(
                min_compare=args.min_compare,
                fail_frac=args.fail_frac,
                iv_median_abs=args.iv_median_abs,
                atm_pct=args.atm_pct,
            ),
        )
        payload = report.to_dict()
        logger.log("drift", **{k: v for k, v in payload.items() if k != "units"})
        if report.vendor_compare_skipped:
            logger.log(
                "vendor_compare_skipped",
                vendor_compared=report.counts.get("vendor_compared"),
                no_vendor_iv=report.counts.get("no_vendor_iv"),
                min_compare=report.thresholds.get("min_compare"),
            )
        if report.surface_check and report.surface_check.get("skipped"):
            logger.log(
                "surface_compare_skipped",
                date=dt.isoformat(),
                surface_date=report.surface_check.get("date"),
            )
        print(_render(report), file=sys.stderr)
        if not args.dry_run:
            path = _write_report(report, data_root)
            print(f"{report.status}  wrote {path}", file=sys.stderr)
        if report.status == FAIL:
            logger.log("job_end", job=JOB, status=FAIL, date=dt.isoformat())
            sent_terminal = True
            _alert_fail(payload, file_vals=file_vals, ping_url=ping_url, autocreate=autocreate)
            return 1
        logger.log("job_end", job=JOB, status=report.status, date=dt.isoformat())
        sent_terminal = True
        ping(ping_url, "", autocreate, body=f"{JOB} ok: {report.counts}")
        return 0
    except (CatalogError, SchemaError, ChainError, DriftError, ValueError, OSError) as exc:
        logger.log("job_error", job=JOB, error=f"{type(exc).__name__}: {exc}")
        print(f"FAIL  drift  {exc}", file=sys.stderr)
        stub = {
            "date": dt.isoformat(),
            "status": FAIL,
            "failures": [str(exc)],
            "generated_at": datetime.now(ET).isoformat(timespec="seconds"),
        }
        if not args.dry_run:
            try:
                path = meta_path(REPORT_NAME, data_root=data_root)
                path.write_text(json.dumps(stub, indent=2) + "\n", encoding="utf-8")
            except OSError as write_exc:
                print(f"warning: could not write report: {write_exc}", file=sys.stderr)
        sent_terminal = True
        _alert_fail(stub, file_vals=file_vals, ping_url=ping_url, autocreate=autocreate)
        return 1
    except BaseException as exc:
        # Deliberately broad, and re-raised: MemoryError, KeyboardInterrupt, a
        # SIGTERM-turned-SystemExit and every bug outside the taxonomy above
        # used to leave the run silent. Report, then let it propagate.
        logger.log("job_error", job=JOB, error=f"{type(exc).__name__}: {exc}",
                   unhandled=True)
        print(f"FAIL  drift  unhandled {type(exc).__name__}: {exc}", file=sys.stderr)
        sent_terminal = True
        ping(ping_url, "/fail", autocreate,
             body=f"{JOB} unhandled {type(exc).__name__}: {exc}"[:10000])
        raise
    finally:
        if not sent_terminal:
            # Reached only if the interpreter left the try block by a route
            # neither handler saw. Still better than silence.
            logger.log("job_end", job=JOB, status=FAIL, date=dt.isoformat(),
                       error="run ended without a terminal event")
            ping(ping_url, "/fail", autocreate,
                 body=f"{JOB} ended without a terminal event")
        logger.close()


if __name__ == "__main__":
    raise SystemExit(main())
