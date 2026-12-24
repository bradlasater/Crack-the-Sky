"""SVI smile fit per (date, root, expiry): the strike dimension.

A raw-SVI (Gatheral) fit of total implied variance ``w(k) = iv^2 * T`` against
log-moneyness ``k = ln(K / F)`` for every expiry with enough strikes::

    w(k) = a + b(rho(k-m) + sqrt((k-m)^2 + sigma^2))

and a :class:`Surface` that evaluates the fitted slices at any ``(K, T)``.

**Input.** The same prices, forward and inversion as the ATM curve
(``pricing.term_structure``), so ``vol(K_atm, T)`` against
``atm_term_structure.atm_iv`` is a cross-check between two datasets. Only OTM
strikes are used: calls above F, puts below. SPX and SPXW only, because the fit
path is European end to end.

**Arbitrage rules.** Every slice that lands passes both, near its data:

* butterfly: ``g(k) >= 0`` up to ``G_PAD_SD`` standard deviations past its
  strikes;
* calendar: ``w`` does not fall below any earlier slice where both have strikes.

A fit that breaks a rule is refit with both as hard constraints
(:func:`_repair_fit`). A slice that still fails is dropped and recorded on
:attr:`Surface.dropped`; a root that keeps no slice raises. Nothing is promised
about strikes further out than the prices reach.

**Evaluation.** :meth:`Surface.vol` interpolates *linearly in total variance*
between the bracketing expiries, each slice at its own forward's log-moneyness,
and holds the nearest slice flat outside the fitted term range. On a fitted
expiry's own T it returns that slice exactly.

**Reading back.** :func:`load_surface` / :meth:`Surface.from_rows` read the
landed parameters; consumers must not refit. Every row stamps ``daycount``, the
vol-time convention of its ``t_years``, and ``blas_threads``, the thread pin the
fit ran under (null when unpinned), because the optimum moves with the count.

The reasons and the measurements are in docs/decisions/svi-fit-and-arbitrage.md.

Run: ``python -m pricing.surface [--date YYYY-MM-DD] [--underlying SPX,SPXW]``
(default date: the previous trading day). For the archive, use
``scripts/build_surface.py``.
"""

from __future__ import annotations

import argparse
import bisect
import math
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
from scipy.optimize import Bounds, NonlinearConstraint, least_squares, minimize, minimize_scalar

from ingest.common import landing
from ingest.common.cli import run_job, with_default_date
from ingest.common.config import Settings
from ingest.common.logging_utils import JsonlLogger
from ingest.common.rates import load_session_curve
from ingest.jobs import parse_underlyings
from pricing.closing_marks import SRC, closing_forwards, read_closing_marks
from pricing.daycount import (
    DEFAULT_DAYCOUNT,
    DayCount,
    DayCountStampError,
    discount_year_fraction,
    hybrid_for,
    is_am_settled,
    require_daycount_stamps,
)
from pricing.term_structure import (
    _invert,
    _legs_by_expiry,
    bars_to_chain,
)

JOB = "surface"
DATASET = "vol_surface"

# SPY is American and VIX smiles live on the VX future; only the European
# index roots have strikes comparable under one BSM inversion.
SURFACE_ROOTS = ("SPX", "SPXW")

# Five SVI parameters want at least five points.
MIN_STRIKES = 5

# Real chains need ~1200 evals; scipy's default is 500. Keep the tolerances at
# 1e-12: a flat slice must drive b onto its zero bound.
MAX_NFEV = 5000

# An OTM close at or below this fraction of the forward is dropped before the
# fit: the tick size dominates its IV. 3e-5 is ~$0.23 at F ~ 7700.
MIN_TIME_VALUE_FRAC = 3e-5

# g(k) is checked past the strikes by G_PAD_SD of the slice's own standard
# deviations, and never further than G_PAD. The check also minimises g between
# the K_STEP lattice points, because a dip can be narrower than any fixed step.
G_PAD = 1.0
G_PAD_SD = 3.0
G_TOL = 1e-8
# The constrained refit is required to beat zero by this margin so the
# guard's G_TOL check afterwards passes comfortably.
G_REPAIR_MARGIN = 1e-6
CAL_TOL = 1e-10
# The calendar floor (in the fit) and the calendar guard (after it) must use the
# same points, multiples of this step in k. On two different grids the guard
# finds hairline crossings that the fit never constrained.
K_STEP = 0.0025

# A repair is kept only while its rms is within this multiple of the mean total
# variance. Past it the arbitrage is in the data, and a repair would invent a
# smile. Real repairs land under 0.12.
REPAIR_MAX_REL_RMS = 0.5
# How many times a constrained refit that ends with g dipping between its
# constrained points adds the dip and resumes (see _repair_fit).
REPAIR_EXCHANGES = 5


class SurfaceError(RuntimeError):
    """A session or slice cannot yield a surface: thin chain or solver failure."""


def blas_thread_pin() -> int | None:
    """The BLAS thread count this process is pinned to, or None when unpinned.

    A landed row can be reproduced only with the count it was fit under, so it is
    stamped. Reading the environment is correct because both writers
    (cronjob.sh and build_surface.py) set it before numpy loads. Never change
    these vars in-process afterwards. See docs/decisions/blas-thread-pin.md.
    """
    raw = os.environ.get("OPENBLAS_NUM_THREADS")
    return int(raw) if raw else None


class SurfaceArbitrageError(SurfaceError):
    """A fit violates butterfly (g(k) < 0) or calendar (w decreasing in T)."""


def _svi_w(k: Any, a: float, b: float, rho: float, m: float, sigma: float) -> Any:
    """Raw-SVI total implied variance at log-moneyness ``k`` (vectorized)."""
    d = np.asarray(k, dtype=float) - m
    return a + b * (rho * d + np.sqrt(d * d + sigma * sigma))


def _g(k: np.ndarray, a: float, b: float, rho: float, m: float, sigma: float) -> np.ndarray:
    """Gatheral's g(k): the implied density is non-negative iff g(k) >= 0.

    w is floored at 1e-12: the domain constraint permits a slice whose minimum
    sits exactly on zero, and g has 1/w terms.
    """
    d = k - m
    sq = np.sqrt(d * d + sigma * sigma)
    w = np.maximum(a + b * (rho * d + sq), 1e-12)
    dw = b * (rho + d / sq)
    d2w = b * sigma * sigma / (sq * sq * sq)
    return (1.0 - k * dw / (2.0 * w)) ** 2 - (dw * dw / 4.0) * (1.0 / w + 0.25) + d2w / 2.0


def _lattice(k_lo: float, k_hi: float) -> np.ndarray:
    """The ``K_STEP`` lattice points in ``[k_lo, k_hi]``, bit-identical across calls."""
    n_lo = math.ceil(k_lo / K_STEP)
    n_hi = math.floor(k_hi / K_STEP)
    return np.arange(n_lo, n_hi + 1, dtype=float) * K_STEP


def _overlap(a_lo: float, a_hi: float, b_lo: float, b_hi: float) -> tuple[float, float] | None:
    """The k-range two fitted slices both have data on, or None if disjoint."""
    lo, hi = max(a_lo, b_lo), min(a_hi, b_hi)
    return (lo, hi) if lo < hi else None


def _calendar_floor(
    k_lo: float, k_hi: float, earlier: list[Any]
) -> tuple[np.ndarray, np.ndarray] | None:
    """Where a new slice must clear the slices before it, and by how much.

    For each ``K_STEP`` lattice point in the new slice's own strike range, the
    floor is the highest total variance of any earlier slice whose strikes also
    reach that point. Points no earlier slice covers are dropped. Returns
    ``(grid, w_floor)``, or None when no earlier slice overlaps at all.
    """
    grid = _lattice(k_lo, k_hi)
    floor = np.full(grid.shape, -np.inf)
    for s in earlier:
        covered = (grid >= s.k_min) & (grid <= s.k_max)
        if covered.any():
            floor[covered] = np.maximum(
                floor[covered], _svi_w(grid[covered], s.a, s.b, s.rho, s.m, s.sigma)
            )
    keep = np.isfinite(floor)
    if not keep.any():
        return None
    return grid[keep], floor[keep]


def _check_floor(sl: Any, grid: np.ndarray, w_floor: np.ndarray) -> None:
    """SurfaceArbitrageError when a fitted slice dips below its calendar floor.

    The same comparison as :class:`Surface` makes afterwards, made here so the
    build can drop the one slice and not the root.
    """
    diff = _svi_w(grid, sl.a, sl.b, sl.rho, sl.m, sl.sigma) - w_floor
    i = int(np.argmin(diff))
    if float(diff[i]) < -CAL_TOL:
        raise SurfaceArbitrageError(
            f"calendar arbitrage: total variance drops {-float(diff[i]):.6g} at "
            f"k={float(grid[i]):.4f} below the slices before {sl.expiration_date}"
        )


def _butterfly_pad(ws: Any) -> float:
    """How far past its strikes a slice's butterfly condition is checked.

    ``G_PAD_SD`` standard deviations of the slice, taking ``sqrt(min w)`` over
    its observed total variances as the standard deviation in ``k`` -- known
    before the fit, so the grid stays fixed through the constrained refit --
    and capped at ``G_PAD``.
    """
    w_min = float(np.min(np.asarray(ws, dtype=float)))
    return min(G_PAD, G_PAD_SD * math.sqrt(max(w_min, 0.0)))


def _butterfly_grid(k_lo: float, k_hi: float, pad: float = G_PAD) -> np.ndarray:
    """The padded k-grid the butterfly guard and the constrained refit share.

    The ``K_STEP`` lattice inside ``[k_lo - pad, k_hi + pad]`` plus both
    ends, so the check reaches exactly as far as the pad says.
    """
    lo, hi = k_lo - pad, k_hi + pad
    return np.unique(np.concatenate([[lo], _lattice(lo, hi), [hi]]))


def _argmin_g_svi(
    grid: np.ndarray, a: float, b: float, rho: float, m: float, sigma: float,
) -> tuple[float, float]:
    """Smallest g(k) over the grid's range, not only at its points, and where.

    Evaluates the grid, then minimises g between the neighbours of every
    local minimum on it: a negative-density band narrower than the spacing
    sits inside the bracket of the nearest grid minimum. Deterministic.
    """
    g = _g(grid, a, b, rho, m, sigma)
    i0 = int(np.argmin(g))
    best, where = float(g[i0]), float(grid[i0])
    n = len(grid)
    if n < 3:
        return best, where
    interior = np.flatnonzero((g[1:-1] <= g[:-2]) & (g[1:-1] <= g[2:])) + 1
    for i in sorted({*interior.tolist(), i0}):
        lo, hi = float(grid[max(i - 1, 0)]), float(grid[min(i + 1, n - 1)])
        res = minimize_scalar(
            lambda k: float(_g(np.array([k]), a, b, rho, m, sigma)[0]),
            bounds=(lo, hi), method="bounded", options={"xatol": 1e-10},
        )
        if float(res.fun) < best:
            best, where = float(res.fun), float(res.x)
    return best, where


def _min_g_svi(grid: np.ndarray, a: float, b: float, rho: float, m: float, sigma: float) -> float:
    """Smallest g(k) over the grid's range; see :func:`_argmin_g_svi`."""
    return _argmin_g_svi(grid, a, b, rho, m, sigma)[0]


def _min_g(grid: np.ndarray, p: np.ndarray) -> float:
    """:func:`_min_g_svi` for fit parameters (w0, b, rho, m, sigma)."""
    w0, b, rho, m, sigma = (float(v) for v in p)
    a = w0 - b * sigma * math.sqrt(1.0 - rho * rho)
    return _min_g_svi(grid, a, b, rho, m, sigma)


def _check_butterfly(
    a: float, b: float, rho: float, m: float, sigma: float, k_lo: float, k_hi: float,
    pad: float = G_PAD,
) -> float:
    """Min of g(k) over the padded range; SurfaceArbitrageError when negative."""
    grid = _butterfly_grid(k_lo, k_hi, pad)
    min_g = _min_g_svi(grid, a, b, rho, m, sigma)
    if min_g < -G_TOL:
        raise SurfaceArbitrageError(
            f"butterfly arbitrage: min g(k) = {min_g:.6g} over "
            f"[{k_lo - pad:.3f}, {k_hi + pad:.3f}] (strikes [{k_lo:.3f}, {k_hi:.3f}]) for "
            f"a={a:.6g} b={b:.6g} rho={rho:.4f} m={m:.4f} sigma={sigma:.4f}"
        )
    return min_g


def _svi_w_jac(ks: np.ndarray, p: np.ndarray) -> np.ndarray:
    """Jacobian of ``w(k; p)`` wrt ``p = (w0, b, rho, m, sigma)``; vectorized.

    ``w0`` stands in for ``a`` (see :func:`fit_slice`), so the derivatives of
    ``a = w0 - b*sigma*sqrt(1-rho^2)`` fold into the b/rho/sigma columns.
    """
    _w0, b, rho, m, sigma = (float(v) for v in p)
    d = ks - m
    q = np.sqrt(d * d + sigma * sigma)
    s = math.sqrt(1.0 - rho * rho)
    return np.column_stack([
        np.ones_like(ks),
        rho * d + q - sigma * s,
        b * d + b * sigma * rho / s,
        b * (-rho - d / q),
        b * sigma / q - b * s,
    ])


def _project_to_feasible(
    p0: np.ndarray, ws: np.ndarray, grid: np.ndarray,
    lower: np.ndarray, upper: np.ndarray,
    w_floor: np.ndarray | None = None, cal_grid: np.ndarray | None = None,
) -> np.ndarray:
    """Nearest point on the p0-to-flat segment that clears the guard margins.

    SLSQP needs a feasible start; from an infeasible one it slides to the flat
    slice. The flat slice (b = 0) has ``g == 1`` everywhere, and above the
    calendar floor it clears both guards, so some point of the segment
    qualifies. The exception is a floor that peaks within the margin of the w0
    bound: that raises :class:`SurfaceArbitrageError`.
    """
    level = float(np.mean(ws))
    if w_floor is not None:
        # Clear the floor by the margin, not only touch it, because ok() asks
        # for the margin.
        level = max(level, float(np.max(w_floor)) + 2 * G_REPAIR_MARGIN)
    flat = np.clip(np.array([level, 0.0, 0.0, 0.0, 0.1]), lower, upper)

    def ok(p: np.ndarray) -> bool:
        if _min_g(grid, p) < G_REPAIR_MARGIN:
            return False
        if w_floor is not None:
            w0, b, rho, m, sigma = (float(v) for v in p)
            a = w0 - b * sigma * math.sqrt(1.0 - rho * rho)
            if float(np.min(_svi_w(cal_grid, a, b, rho, m, sigma) - w_floor)) < G_REPAIR_MARGIN:
                return False
        return True

    if ok(p0):
        return p0
    if not ok(flat):
        # The flat slice has the highest minimum variance on the segment, so no
        # other point on it is feasible either.
        raise SurfaceArbitrageError(
            f"calendar floor peaks at {float(np.max(w_floor)):.6g}, within the "
            f"repair margin of the w0 bound {upper[0]:g}: no feasible seed exists"
        )
    for t in np.linspace(0.05, 1.0, 20):
        p = (1.0 - t) * p0 + t * flat
        if ok(p):
            return p
    return flat


def _repair_fit(
    ks: np.ndarray, ws: np.ndarray, residuals: Any, grid: np.ndarray,
    lower: np.ndarray, upper: np.ndarray, seed: np.ndarray, x0: np.ndarray,
    w_floor: np.ndarray | None = None, cal_grid: np.ndarray | None = None,
) -> np.ndarray | None:
    """Constrained refit: same objective, plus the guards as hard constraints.

    Butterfly: g(k) >= G_REPAIR_MARGIN on this slice's padded guard grid.
    Calendar (when the build path chains earlier slices): w(k) >= w_floor(k)
    on ``cal_grid`` (:func:`_calendar_floor`). Runs SLSQP from the unconstrained
    optimum and from the data seed, each projected onto the feasible region, and
    keeps the feasible candidate with the lower cost. Returns None when neither
    run is feasible; :func:`fit_slice` then lets its guards raise.

    SLSQP constrains g only at the grid's points, so a run can end with a dip
    between them. Each run is therefore an exchange loop: the dip joins the
    constrained points, with a dense patch around it, and the run resumes from
    its projection, up to ``REPAIR_EXCHANGES`` times.
    """
    def objective(p: np.ndarray) -> float:
        r = residuals(p)
        return 0.5 * float(np.dot(r, r))

    def objective_jac(p: np.ndarray) -> np.ndarray:
        return _svi_w_jac(ks, p).T @ residuals(p)

    def guard_on(points: np.ndarray) -> NonlinearConstraint:
        def constraint(p: np.ndarray) -> np.ndarray:
            w0, b, rho, m, sigma = (float(v) for v in p)
            a = w0 - b * sigma * math.sqrt(1.0 - rho * rho)
            parts = [_g(points, a, b, rho, m, sigma)]
            if w_floor is not None:
                parts.append(_svi_w(cal_grid, a, b, rho, m, sigma) - w_floor)
            return np.concatenate(parts)

        # The margin is for the butterfly rows only. On the calendar rows it
        # would lift total variance a little more with every chained repair.
        lb = np.full(len(points), G_REPAIR_MARGIN)
        if w_floor is not None:
            lb = np.concatenate([lb, np.zeros(len(cal_grid))])
        return NonlinearConstraint(constraint, lb, np.inf, jac="3-point")

    def dip(p: np.ndarray) -> float:
        w0, b, rho, m, sigma = (float(v) for v in p)
        a = w0 - b * sigma * math.sqrt(1.0 - rho * rho)
        return _argmin_g_svi(grid, a, b, rho, m, sigma)[1]

    def feasible(p: np.ndarray) -> bool:
        if _min_g(grid, p) < -G_TOL:
            return False
        if w_floor is not None:
            w0, b, rho, m, sigma = (float(v) for v in p)
            a = w0 - b * sigma * math.sqrt(1.0 - rho * rho)
            if float(np.min(_svi_w(cal_grid, a, b, rho, m, sigma) - w_floor)) < -CAL_TOL:
                return False
        return True

    candidates: list[tuple[float, np.ndarray]] = []
    for start in (x0, seed):
        points = grid
        p = start
        for _ in range(REPAIR_EXCHANGES + 1):
            res = minimize(
                objective,
                _project_to_feasible(p, ws, points, lower, upper, w_floor, cal_grid),
                method="SLSQP", jac=objective_jac, bounds=Bounds(lower, upper),
                constraints=[guard_on(points)], options={"ftol": 1e-12, "maxiter": 1000},
            )
            if feasible(res.x):
                candidates.append((objective(res.x), res.x))
                break
            if _min_g(points, res.x) >= G_REPAIR_MARGIN / 2 and w_floor is not None:
                break  # a calendar shortfall, which more butterfly points cannot fix
            # A patch around the dip, not the one point: a narrow dip pinned
            # at one point moves to the next gap, and the loop cycles.
            k = dip(res.x)
            patch = k + np.linspace(-K_STEP, K_STEP, 21)
            points = np.union1d(points, patch[(patch >= grid[0]) & (patch <= grid[-1])])
            p = res.x
    if not candidates:
        return None
    candidates.sort(key=lambda c: c[0])
    return candidates[0][1]


@dataclass(frozen=True)
class SliceFit:
    """The five raw-SVI parameters plus fit diagnostics for one expiry."""

    a: float
    b: float
    rho: float
    m: float
    sigma: float
    rms_error: float
    min_g: float


def fit_slice(
    ks: Any, ws: Any,
    floor: Slice | SliceFit | None = None, cal_grid: np.ndarray | None = None,
    w_floor: np.ndarray | None = None,
) -> SliceFit:
    """Raw-SVI fit of one expiry's total variances; loud on thin input.

    ``ks`` is log-moneyness ``ln(K/F)``, ``ws`` the matching total implied
    variances ``iv^2 * T``. Raises :class:`SurfaceError` for fewer than
    MIN_STRIKES points or a solver failure, and :class:`SurfaceArbitrageError`
    when even the arbitrage-constrained refit prices a negative density.

    The build passes ``cal_grid`` with ``w_floor``, the total variance the slice
    must clear at each of those points (:func:`_calendar_floor`). ``floor`` --
    one slice, evaluated on ``cal_grid`` -- is the older form, for callers that
    have exactly one predecessor. Without either, only the butterfly rule holds.
    """
    ks = np.asarray(ks, dtype=float)
    ws = np.asarray(ws, dtype=float)
    if ks.size != ws.size:
        raise SurfaceError(f"k and w lengths differ: {ks.size} vs {ws.size}")
    if ks.size < MIN_STRIKES:
        raise SurfaceError(
            f"need at least {MIN_STRIKES} strikes to fit five SVI parameters, "
            f"got {ks.size}"
        )
    if not (np.all(np.isfinite(ks)) and np.all(np.isfinite(ws)) and np.all(ws > 0)):
        raise SurfaceError("k and w must be finite with w > 0")

    order = np.argsort(ks)
    ks = ks[order]
    ws = ws[order]

    # The seed comes from the data, so a refit gives the same parameters. The
    # wing slopes give b: asymptotically dw/dk is b(1+rho) on the right and
    # -b(1-rho) on the left, so (right-left)/2 = b.
    left = float((ws[1] - ws[0]) / (ks[1] - ks[0]))
    right = float((ws[-1] - ws[-2]) / (ks[-1] - ks[-2]))
    seed = np.array([
        max(float(ws.min()), 1e-8),        # w0 ~= the curve's minimum
        max((right - left) / 2.0, 1e-4),   # b from the wing slopes
        -0.5,                              # rho: index skew is negative
        float(ks[np.argmin(np.abs(ks))]),  # m at the strike nearest F
        0.1,                               # sigma
    ])
    # Keep m inside the quoted strikes. A free m can escape to a fit that is good
    # in range but has a wing with negative density.
    lower = np.array([0.0, 0.0, -0.999, float(ks[0]), 1e-4])
    upper = np.array([10.0, 10.0, 0.999, float(ks[-1]), 5.0])
    seed = np.clip(seed, lower, upper)

    def residuals(p: np.ndarray) -> np.ndarray:
        w0, b, rho, m, sigma = p
        # w0, the minimum of w(k), stands in for a, so "w(k) >= 0 for all k" is
        # exactly the box bound w0 >= 0.
        a = w0 - b * sigma * math.sqrt(1.0 - rho * rho)
        return _svi_w(ks, a, b, rho, m, sigma) - ws

    try:
        # Tight tolerances: a flat slice must drive b onto its zero bound,
        # not park at the seed because the gradient fell under gtol.
        fit = least_squares(residuals, seed, bounds=(lower, upper),
                            ftol=1e-12, xtol=1e-12, gtol=1e-12,
                            max_nfev=MAX_NFEV)
    except Exception as exc:  # noqa: BLE001 - a solver failure is a fit failure
        raise SurfaceError(f"SVI least_squares raised: {exc}") from exc
    if not fit.success:
        raise SurfaceError(f"SVI fit did not converge: {fit.message}")

    x = fit.x
    pad = _butterfly_pad(ws)
    grid = _butterfly_grid(float(ks[0]), float(ks[-1]), pad)
    if w_floor is None and floor is not None and cal_grid is not None:
        w_floor = _svi_w(cal_grid, floor.a, floor.b, floor.rho, floor.m, floor.sigma)
    if cal_grid is None:
        w_floor = None

    def violates(p: np.ndarray) -> bool:
        if _min_g(grid, p) < -G_TOL:
            return True
        if w_floor is not None:
            w0, b, rho, m, sigma = (float(v) for v in p)
            a = w0 - b * sigma * math.sqrt(1.0 - rho * rho)
            if float(np.min(_svi_w(cal_grid, a, b, rho, m, sigma) - w_floor)) < -CAL_TOL:
                return True
        return False

    if violates(x):
        # Refit under both rules. Keep the repair only while it still explains
        # the slice; otherwise the guards below raise.
        repaired = _repair_fit(ks, ws, residuals, grid, lower, upper, seed, x,
                               w_floor, cal_grid)
        if repaired is not None:
            r = float(np.sqrt(np.mean(residuals(repaired) ** 2)))
            if r <= REPAIR_MAX_REL_RMS * float(np.mean(ws)):
                x = repaired

    w0, b, rho, m, sigma = (float(v) for v in x)
    a = w0 - b * sigma * math.sqrt(1.0 - rho * rho)
    rms = float(np.sqrt(np.mean(residuals(x) ** 2)))
    min_g = _check_butterfly(a, b, rho, m, sigma, float(ks[0]), float(ks[-1]), pad)
    return SliceFit(a=a, b=b, rho=rho, m=m, sigma=sigma, rms_error=rms, min_g=min_g)


@dataclass(frozen=True)
class Slice:
    """One fitted expiry: raw SVI over ``k = ln(K/F)``, ``w = iv^2 * T``."""

    expiration_date: str
    dte: int
    t_years: float
    forward: float
    a: float
    b: float
    rho: float
    m: float
    sigma: float
    k_min: float
    k_max: float
    n_strikes: int
    rms_error: float
    min_g: float
    rate: float
    daycount: str
    # BLAS thread pin the fit ran under; None when unpinned. Defaulted so
    # synthetic in-memory slices need no stamp; landed rows always carry the
    # column (null is itself the record of an unpinned fit).
    blas_threads: int | None = None

    def total_variance(self, k: float) -> float:
        d = k - self.m
        return self.a + self.b * (self.rho * d + math.hypot(d, self.sigma))

    def vol(self, K: float) -> float:
        """Implied vol at strike ``K`` on this slice's own expiry."""
        if K <= 0:
            raise ValueError(f"strike must be positive, got {K}")
        return math.sqrt(self.total_variance(math.log(K / self.forward)) / self.t_years)


@dataclass(frozen=True)
class DroppedSlice:
    """An expiry the build could not fit, and why; the rest of the root still lands."""

    expiration_date: str
    dte: int
    reason: str  # "ErrorType: message"


class Surface:
    """The fitted slices of one (date, root): calendar-checked, evaluable.

    Construction is the calendar guard: total variance must be non-decreasing
    in T at every k across the fitted slices, else SurfaceArbitrageError.
    """

    def __init__(
        self, d: date, underlying: str, slices: list[Slice],
        dropped: tuple[DroppedSlice, ...] = (),
    ) -> None:
        if not slices:
            raise SurfaceError(f"no fitted slices for {underlying} on {d}")
        self.date = d.isoformat()
        self.underlying = underlying
        self.slices = sorted(slices, key=lambda s: s.t_years)
        # A surface read back from the warehouse has none: only kept slices land.
        self.dropped = tuple(dropped)
        self._check_calendar()

    def _check_calendar(self) -> None:
        """Total variance non-decreasing in T wherever two slices both have data.

        Compared at the ``K_STEP`` lattice points in the overlap of the two strike
        ranges, the points the fit-time floor constrained. Every pair, not only
        neighbours: a middle slice says nothing about strikes it does not have.
        """
        for j, later in enumerate(self.slices):
            for earlier in self.slices[:j]:
                span = _overlap(earlier.k_min, earlier.k_max, later.k_min, later.k_max)
                if span is None:
                    continue
                grid = _lattice(*span)
                if grid.size:
                    self._check_pair(earlier, later, grid)

    def _check_pair(self, earlier: Slice, later: Slice, grid: np.ndarray) -> None:
        diff = (
            _svi_w(grid, later.a, later.b, later.rho, later.m, later.sigma)
            - _svi_w(grid, earlier.a, earlier.b, earlier.rho, earlier.m, earlier.sigma)
        )
        worst = float(np.min(diff))
        if worst < -CAL_TOL:
            raise SurfaceArbitrageError(
                f"calendar arbitrage: total variance drops {abs(worst):.6g} at "
                f"k={float(grid[np.argmin(diff)]):.4f} between "
                f"{earlier.expiration_date} (T={earlier.t_years:.4f}) and "
                f"{later.expiration_date} (T={later.t_years:.4f})"
            )

    def vol(self, K: float, T: float) -> float:
        """Implied vol at strike ``K`` and time ``T`` years.

        ``T`` must be in the same vol-time convention as the landed slices
        (stamped on each row as ``daycount``). Linear in total variance
        between the bracketing expiries, each slice evaluated at its own
        forward's log-moneyness; the nearest slice is held flat outside the
        fitted term range. T landing exactly on a fitted expiry returns that
        slice, bit-for-bit.
        """
        if K <= 0 or T <= 0:
            raise ValueError(f"K and T must be positive, got K={K} T={T}")
        ts = [s.t_years for s in self.slices]
        if ts[0] >= T:
            return self.slices[0].vol(K)
        if ts[-1] <= T:
            return self.slices[-1].vol(K)
        i = bisect.bisect_right(ts, T)  # ts[i-1] <= T < ts[i]
        lo, hi = self.slices[i - 1], self.slices[i]
        w_lo = lo.total_variance(math.log(K / lo.forward))
        w_hi = hi.total_variance(math.log(K / hi.forward))
        w = w_lo + (w_hi - w_lo) * (T - lo.t_years) / (hi.t_years - lo.t_years)
        return math.sqrt(w / T)

    def __len__(self) -> int:
        return len(self.slices)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Surface({self.underlying} {self.date}, {len(self.slices)} slices)"

    @classmethod
    def from_rows(cls, rows: list[dict[str, Any]]) -> Surface:
        """Project landed ``vol_surface`` records into a calendar-checked Surface.

        ``Slice`` fields are the schema columns with the ``svi_`` prefix
        stripped from the five parameters. ``date`` / ``underlying`` / ``src``
        are Surface-level (or write-only). Mixed dates or roots fail loud --
        a partition holds every root for the session, and each Surface is
        one root. Construction still runs :meth:`_check_calendar`, so a
        tampered parquet cannot evaluate as a smile.
        """
        if not rows:
            raise SurfaceError("no vol_surface rows")
        try:
            require_daycount_stamps(rows, context="vol_surface")
        except DayCountStampError as exc:
            raise SurfaceError(str(exc)) from exc
        for i, r in enumerate(rows):
            if "blas_threads" not in r:
                raise SurfaceError(
                    f"vol_surface: row {i} has no blas_threads column -- the "
                    "partition predates the thread-pin stamp and the dataset "
                    "must be rebuilt (docs/plans/trading-day-calendar.md)"
                )
        dates = {str(r["date"])[:10] for r in rows}
        underlyings = {str(r["underlying"]) for r in rows}
        if len(dates) != 1 or len(underlyings) != 1:
            raise SurfaceError(
                f"from_rows expects one (date, underlying), got "
                f"dates={sorted(dates)} underlyings={sorted(underlyings)}"
            )
        d = date.fromisoformat(dates.pop())
        underlying = underlyings.pop()
        if underlying not in SURFACE_ROOTS:
            raise SurfaceError(
                f"surface fits the European index roots {SURFACE_ROOTS}, "
                f"got {underlying!r}"
            )
        slices = [_slice_from_row(r) for r in rows]
        expiries = [s.expiration_date for s in slices]
        if len(expiries) != len(set(expiries)):
            raise SurfaceError(
                f"duplicate expiries in vol_surface rows for {underlying} on {d}"
            )
        return cls(d, underlying, slices)


def _slice_from_row(row: dict[str, Any]) -> Slice:
    """One landed vol_surface record → Slice. Prefix map is the schema contract."""
    return Slice(
        expiration_date=str(row["expiration_date"])[:10],
        dte=int(row["dte"]),
        t_years=float(row["t_years"]),
        forward=float(row["forward"]),
        a=float(row["svi_a"]),
        b=float(row["svi_b"]),
        rho=float(row["svi_rho"]),
        m=float(row["svi_m"]),
        sigma=float(row["svi_sigma"]),
        k_min=float(row["k_min"]),
        k_max=float(row["k_max"]),
        n_strikes=int(row["n_strikes"]),
        rms_error=float(row["rms_error"]),
        min_g=float(row["min_g"]),
        rate=float(row["rate"]),
        daycount=str(row["daycount"]),
        blas_threads=(
            None if row["blas_threads"] is None else int(row["blas_threads"])
        ),
    )


def _expiry_points(
    F: float, T: float, r: float, legs: dict[float, dict[str, float]],
) -> tuple[list[float], list[float]]:
    """One expiry's filtered OTM (k, w) points, sorted by k.

    Calls above F and puts below. Closes at or below ``MIN_TIME_VALUE_FRAC`` of
    the forward are dropped.
    """
    ks: list[float] = []
    ws: list[float] = []
    for K, leg in sorted(legs.items()):
        if K > F:
            kind = "call"
        elif K < F:
            kind = "put"
        else:  # a strike exactly on the forward belongs to neither wing
            continue
        px = leg.get(kind)
        if px is None or px <= MIN_TIME_VALUE_FRAC * F:
            continue
        iv = _invert(px, F, K, T, r, kind)
        if iv is None:
            continue
        ks.append(math.log(K / F))
        ws.append(iv * iv * T)
    return ks, ws


def _fit_expiry(
    expiry: str, dte: int, T: float, F: float, r: float,
    ks: list[float], ws: list[float],
    stamp: str, blas_threads: int | None,
    cal_grid: np.ndarray | None = None, w_floor: np.ndarray | None = None,
) -> Slice:
    """Fit one expiry's filtered OTM points and assemble its Slice.

    ``cal_grid``/``w_floor`` carry the calendar constraint from the slices
    already fitted. ``stamp`` is ``name_for`` of the convention that produced
    ``T``, and ``blas_threads`` the pin the fit runs under. Both are stamped at
    fit time, so nothing later can relabel the row.
    """
    fit = fit_slice(ks, ws, cal_grid=cal_grid, w_floor=w_floor)
    return Slice(
        expiration_date=expiry, dte=dte, t_years=T, forward=F,
        a=fit.a, b=fit.b, rho=fit.rho, m=fit.m, sigma=fit.sigma,
        k_min=ks[0], k_max=ks[-1], n_strikes=len(ks),
        rms_error=fit.rms_error, min_g=fit.min_g, rate=r,
        daycount=stamp, blas_threads=blas_threads,
    )


def build_surfaces(
    bars: list[dict[str, Any]],
    d: date,
    roots: tuple[str, ...] = SURFACE_ROOTS,
    data_root: Path | str | None = None,
    rate_fn: Callable[[date, float], float] | None = None,
    daycount: DayCount = DEFAULT_DAYCOUNT,
) -> dict[str, Surface]:
    """One Surface per root for a session; pure, so it is testable.

    ``rate_fn(as_of, T) -> float`` defaults to the curve the daily job saw.
    ``daycount`` decides vol time only: the rate tenor is money time and stays
    ACT/365. The calendar guard chains on that T, so every slice in one fit must
    share it. Vol time runs to the root's settlement: an SPX slice gets one
    session less than the SPXW slice on the same date.
    """
    bad = [r for r in roots if r not in SURFACE_ROOTS]
    if bad:
        raise SurfaceError(
            f"surface fits the European index roots {SURFACE_ROOTS}, got {bad}"
        )
    if rate_fn is None:
        def rate_fn(as_of: date, T: float) -> float:
            return load_session_curve(as_of, data_root).at(T)

    blas = blas_thread_pin()

    surfaces: dict[str, Surface] = {}
    for root in roots:
        chain = bars_to_chain(bars, root)
        if not chain:
            continue

        def _rate_for_expiry(expiry: date) -> float:
            return rate_fn(d, discount_year_fraction(d, expiry))

        forwards = closing_forwards(chain, root, d, _rate_for_expiry)
        legs = _legs_by_expiry(chain)
        # SPX monthlies settle at the open, SPXW at the close. See
        # docs/decisions/settlement-and-half-days.md.
        am = is_am_settled(root)

        # Two passes: first each expiry's points, which decide eligibility, then
        # the fits in expiry order, each floored by the slices already kept.
        pending = []
        for fwd in forwards:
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
            stamp = daycount.name_for(d, expiry, am_settled=am)
            F = float(fwd["forward"])
            r = _rate_for_expiry(expiry)
            ks, ws = _expiry_points(F, T, r, legs.get(fwd["expiration_date"], {}))
            if len(ks) < MIN_STRIKES:
                continue
            pending.append((fwd["expiration_date"], dte, T, F, r, ks, ws, stamp))

        # A slice that cannot be fit is dropped, not the root. The chain goes on
        # from the kept slices.
        slices: list[Slice] = []
        dropped: list[DroppedSlice] = []
        for expiry, dte, T, F, r, ks, ws, stamp in pending:
            cal = _calendar_floor(ks[0], ks[-1], slices)
            try:
                sl = _fit_expiry(expiry, dte, T, F, r, ks, ws, stamp, blas,
                                 cal_grid=None if cal is None else cal[0],
                                 w_floor=None if cal is None else cal[1])
                if cal is not None:
                    _check_floor(sl, *cal)
            except SurfaceError as exc:
                dropped.append(DroppedSlice(
                    str(expiry)[:10], dte, f"{type(exc).__name__}: {exc}"))
                continue
            slices.append(sl)
        if pending and not slices:
            raise SurfaceError(
                f"every {root} slice on {d} was dropped: "
                + "; ".join(f"{x.expiration_date} {x.reason}" for x in dropped)
            )
        if slices:
            surfaces[root] = Surface(d, root, slices, tuple(dropped))
    return surfaces


def rows_from_surfaces(surfaces: dict[str, Surface]) -> list[dict[str, Any]]:
    """Flat vol_surface records for the archive write."""
    rows: list[dict[str, Any]] = []
    for root, surface in surfaces.items():
        for s in surface.slices:
            rows.append({
                "date": surface.date,
                "underlying": root,
                "expiration_date": s.expiration_date,
                "dte": s.dte,
                "t_years": s.t_years,
                "daycount": s.daycount,
                "forward": s.forward,
                "svi_a": s.a,
                "svi_b": s.b,
                "svi_rho": s.rho,
                "svi_m": s.m,
                "svi_sigma": s.sigma,
                "k_min": s.k_min,
                "k_max": s.k_max,
                "n_strikes": s.n_strikes,
                "rms_error": s.rms_error,
                "min_g": s.min_g,
                "rate": s.rate,
                "src": SRC,
                "blas_threads": s.blas_threads,
            })
    rows.sort(key=lambda x: (x["underlying"], x["expiration_date"]))
    return rows


def build_for_date(
    settings: Settings, d: date, roots: tuple[str, ...] = SURFACE_ROOTS,
    daycount: DayCount | None = None,
) -> dict[str, Surface]:
    """Read the partition and fit one surface per root.

    ``daycount`` defaults to the hybrid bound to this warehouse's calendar,
    not to a process-global ``DATA_ROOT``, so a staging rebuild cannot silently
    price off the box calendar.
    """
    if daycount is None:
        daycount = hybrid_for(settings.data_root)
    curve = load_session_curve(d, settings.data_root)
    return build_surfaces(
        read_closing_marks(settings, d), d, roots, settings.data_root,
        rate_fn=lambda _as_of, T: curve.at(T),
        daycount=daycount,
    )


@dataclass(frozen=True)
class SessionBuild:
    """What one session's fit produced: the roots that landed, and why the rest did not."""

    surfaces: dict[str, Surface]
    failures: dict[str, str]  # root -> "ErrorType: message"


def build_session(
    settings: Settings, d: date, roots: tuple[str, ...] = SURFACE_ROOTS,
    daycount: DayCount | None = None,
) -> SessionBuild:
    """Fit each root on its own, so one root's failure cannot discard another.

    A root that raises :class:`SurfaceError` (arbitrage guards included) is
    recorded in ``failures`` and the others still land. A root with no chain is
    in neither map.

    The scheduled job and the archive rebuild go through this.
    :func:`build_for_date` stays strict, for callers that want the exception
    itself (``scripts/diagnose_surface_coverage.py``).
    """
    if daycount is None:
        daycount = hybrid_for(settings.data_root)
    curve = load_session_curve(d, settings.data_root)
    bars = read_closing_marks(settings, d)
    surfaces: dict[str, Surface] = {}
    failures: dict[str, str] = {}
    for root in roots:
        try:
            surfaces.update(build_surfaces(
                bars, d, (root,), settings.data_root,
                rate_fn=lambda _as_of, T: curve.at(T),
                daycount=daycount,
            ))
        except SurfaceError as exc:
            failures[root] = f"{type(exc).__name__}: {exc}"
    return SessionBuild(surfaces, failures)


def write_rows(settings: Settings, d: date, rows: list[dict[str, Any]]) -> Path:
    """Write one session's rows, replacing this job's previous output.

    A second file would make a reader see every (date, root, expiry) twice.
    """
    return landing.replace_clean(DATASET, d, rows, JOB, settings.data_root)


def load_surface(settings: Settings, d: date, underlying: str) -> Surface:
    """Read one (date, root) smile back from the ``vol_surface`` partition.

    A missing partition, an empty root, or rows that fail the calendar guard
    raise :class:`SurfaceError` / :class:`SurfaceArbitrageError`. There is no
    silent fallback to a refit.
    """
    import pyarrow.parquet as pq

    if underlying not in SURFACE_ROOTS:
        raise SurfaceError(
            f"surface fits the European index roots {SURFACE_ROOTS}, "
            f"got {underlying!r}"
        )
    part = Path(settings.data_root) / "clean" / DATASET / f"dt={d.isoformat()}"
    paths = sorted(part.glob("*.parquet")) if part.is_dir() else []
    if not paths:
        raise SurfaceError(f"no {DATASET} partition for {d}")
    rows: list[dict[str, Any]] = []
    for path in paths:
        rows.extend(pq.read_table(path).to_pylist())
    filtered = [r for r in rows if r.get("underlying") == underlying]
    if not filtered:
        raise SurfaceError(f"no {DATASET} rows for {underlying} on {d}")
    # from_rows accepts any single date, so a misplaced partition would answer
    # as another session.
    row_dates = {str(r["date"])[:10] for r in filtered}
    want = d.isoformat()
    if row_dates != {want}:
        raise SurfaceError(
            f"{DATASET} rows for {underlying} in dt={want} have "
            f"date={sorted(row_dates)}"
        )
    return Surface.from_rows(filtered)


def _main_fn(
    args: argparse.Namespace, settings: Settings, logger: JsonlLogger
) -> dict[str, Any]:
    d = date.fromisoformat(args.date)
    roots = tuple(parse_underlyings(args.underlying, list(SURFACE_ROOTS)))

    build = build_session(settings, d, roots)
    surfaces = build.surfaces
    for root, why in sorted(build.failures.items()):
        logger.log("surface_root_failed", date=d.isoformat(), root=root, error=why)
        print(f"FAIL  {root}  {why}", file=sys.stderr)
    if not surfaces:
        failed = "; ".join(f"{r}: {w}" for r, w in sorted(build.failures.items()))
        raise SurfaceError(
            f"no surface for {d}: "
            + (failed or f"no option_minute_bars, or no expiry with at least "
                         f"{MIN_STRIKES} OTM strikes for roots {list(roots)}")
        )

    # coverage_audit reads these events back.
    dropped = 0
    for root in sorted(surfaces):
        for x in surfaces[root].dropped:
            dropped += 1
            logger.log("surface_slice_dropped", date=d.isoformat(), root=root,
                       expiry=x.expiration_date, dte=x.dte, reason=x.reason)
            print(f"DROP  {root} {x.expiration_date} dte={x.dte}  {x.reason}",
                  file=sys.stderr)

    rows = rows_from_surfaces(surfaces)
    by_root = {root: len(s.slices) for root, s in surfaces.items()}
    logger.log("surface", date=d.isoformat(), slices=len(rows), by_root=by_root)
    for root in sorted(surfaces):
        for s in surfaces[root].slices:
            print(f"  {root} {s.expiration_date} dte={s.dte} n={s.n_strikes} "
                  f"a={s.a:.6g} b={s.b:.6g} rho={s.rho:+.4f} m={s.m:+.4f} "
                  f"sigma={s.sigma:.4f} rms={s.rms_error:.3g} min_g={s.min_g:.4f}",
                  file=sys.stderr)
    print(f"PASS  {len(rows)} slices  "
          + "  ".join(f"{k}={v}" for k, v in sorted(by_root.items())), file=sys.stderr)

    if not args.dry_run:
        path = write_rows(settings, d, rows)
        print(f"PASS  wrote {path}", file=sys.stderr)
    # A root that failed still lands the others and exits 0; coverage_audit
    # is what makes a missing SPXW loud (FAIL) and a missing SPX visible (WARN).
    return {"rows": len(rows), "roots": len(surfaces), "roots_failed": len(build.failures),
            "slices_dropped": dropped}


def main(argv: list[str] | None = None) -> int:
    """CLI for the scheduled T-1 run; exits 0 on success, 1 on failure.

    ``--date`` defaults to the previous trading day. Bulk history does *not* come
    through here: ``scripts/build_surface.py`` calls :func:`build_session`
    directly, so a backfill neither pings a monitor nor trips the trading-day
    gate.
    """
    argv = with_default_date(list(argv) if argv is not None else sys.argv[1:])
    return run_job(JOB, _main_fn, argv)  # run_job exits; return is for tests


if __name__ == "__main__":
    raise SystemExit(main())
