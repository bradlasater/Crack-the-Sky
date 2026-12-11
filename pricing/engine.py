"""Pricing engines: analytic European BSM and American CRR bump-and-revalue.

SPY is American; SPX/SPXW are European. The identity and finite-difference
suites run against :class:`EuropeanBSM` so American early-exercise value
cannot contaminate them.
"""

from __future__ import annotations

import math
from typing import Any, Protocol, runtime_checkable

import numpy as np

from pricing.bsm import CallPut, resolve_q
from pricing.bsm import greeks as bsm_greeks
from pricing.bsm import price as bsm_price
from pricing.conventions import (
    DEFAULT_CONVENTIONS,
    GreeksCatalog,
    GreeksConventions,
    apply_conventions,
)

ArrayLike = Any


@runtime_checkable
class Engine(Protocol):
    """Common Greek *names* for European analytic and American tree engines."""

    name: str

    def price(
        self,
        S: ArrayLike,
        K: ArrayLike,
        T: ArrayLike,
        r: ArrayLike,
        sigma: ArrayLike,
        call_put: CallPut | ArrayLike = "call",
        *,
        q: ArrayLike | None = None,
        F: ArrayLike | None = None,
    ) -> Any: ...

    def greeks(
        self,
        S: ArrayLike,
        K: ArrayLike,
        T: ArrayLike,
        r: ArrayLike,
        sigma: ArrayLike,
        call_put: CallPut | ArrayLike = "call",
        *,
        q: ArrayLike | None = None,
        F: ArrayLike | None = None,
        conventions: GreeksConventions = DEFAULT_CONVENTIONS,
    ) -> GreeksCatalog: ...


class EuropeanBSM:
    """Closed-form BSM. Implements :class:`Engine`."""

    name = "european_bsm"

    def price(
        self,
        S: ArrayLike,
        K: ArrayLike,
        T: ArrayLike,
        r: ArrayLike,
        sigma: ArrayLike,
        call_put: CallPut | ArrayLike = "call",
        *,
        q: ArrayLike | None = None,
        F: ArrayLike | None = None,
    ) -> Any:
        return bsm_price(S, K, T, r, sigma, call_put, q=q, F=F)

    def greeks(
        self,
        S: ArrayLike,
        K: ArrayLike,
        T: ArrayLike,
        r: ArrayLike,
        sigma: ArrayLike,
        call_put: CallPut | ArrayLike = "call",
        *,
        q: ArrayLike | None = None,
        F: ArrayLike | None = None,
        conventions: GreeksConventions = DEFAULT_CONVENTIONS,
    ) -> GreeksCatalog:
        return bsm_greeks(S, K, T, r, sigma, call_put, q=q, F=F, conventions=conventions)


_CALL_PUT = {"call": True, "c": True, "put": False, "p": False}


def _is_call(call_put: Any) -> bool:
    """Strict call/put normalizer shared by every CRR entry point.

    ``str(x).lower().startswith("c")`` silently read "invalid" as a put and
    priced it, which differs from the BSM API and turns a typo into a
    plausible number.
    """
    key = str(call_put).strip().lower()
    if key not in _CALL_PUT:
        raise ValueError(f"call_put must be call/put, got {call_put!r}")
    return _CALL_PUT[key]


def crr_price(
    S: float,
    K: float,
    T: float,
    r: float,
    sigma: float,
    call_put: CallPut = "call",
    *,
    q: float = 0.0,
    n_steps: int = 401,
    american: bool = True,
) -> float:
    """Cox–Ross–Rubinstein binomial price (scalar)."""
    if S <= 0 or K <= 0 or T <= 0 or sigma <= 0:
        raise ValueError("S, K, T, sigma must all be strictly positive")
    n = int(n_steps)
    if n < 2:
        raise ValueError("n_steps must be >= 2")
    is_call = _is_call(call_put)
    dt = T / n
    u = float(np.exp(sigma * np.sqrt(dt)))
    d = 1.0 / u
    a = float(np.exp((r - q) * dt))
    denom = u - d
    if abs(denom) < 1e-18:
        raise ValueError("CRR u-d underflow")
    p = (a - d) / denom
    if not (0.0 <= p <= 1.0):
        # A CRR tree is only arbitrage-free while d < e^{(r-q)dt} < u. Clipping
        # p silently changes the expected growth rate and returns a
        # plausible-looking but wrong price, which is worse than no price.
        # More steps shrink dt and usually restore the condition.
        raise ValueError(
            f"CRR risk-neutral probability {p:.6g} outside [0, 1]: the tree is "
            f"not arbitrage-free at n_steps={n} (needs d < exp((r-q)dt) < u, "
            f"got d={d:.6g}, exp((r-q)dt)={a:.6g}, u={u:.6g}). "
            "Increase n_steps, or check sigma/r/q."
        )
    disc = float(np.exp(-r * dt))
    j = np.arange(n + 1, dtype=float)
    spot = S * u**j * d ** (n - j)
    value = np.maximum(spot - K, 0.0) if is_call else np.maximum(K - spot, 0.0)
    for i in range(n - 1, -1, -1):
        value = disc * (p * value[1:] + (1.0 - p) * value[:-1])
        if american:
            j = np.arange(i + 1, dtype=float)
            spot_i = S * u**j * d ** (i - j)
            value = np.maximum(value, spot_i - K) if is_call else np.maximum(value, K - spot_i)
    return float(value[0])


class AmericanCRR:
    """American CRR tree; Greeks by bump-and-revalue of the same names."""

    name = "american_crr"

    def __init__(self, n_steps: int = 401) -> None:
        self.n_steps = int(n_steps)

    def price(
        self,
        S: ArrayLike,
        K: ArrayLike,
        T: ArrayLike,
        r: ArrayLike,
        sigma: ArrayLike,
        call_put: CallPut | ArrayLike = "call",
        *,
        q: ArrayLike | None = None,
        F: ArrayLike | None = None,
    ) -> float:
        S_ = float(np.asarray(S, dtype=float))
        K_ = float(np.asarray(K, dtype=float))
        T_ = float(np.asarray(T, dtype=float))
        r_ = float(np.asarray(r, dtype=float))
        sig = float(np.asarray(sigma, dtype=float))
        qv = float(resolve_q(S_, T_, r_, q=q, F=F))
        cp: CallPut = "call" if _is_call(call_put) else "put"
        return crr_price(S_, K_, T_, r_, sig, cp, q=qv, n_steps=self.n_steps, american=True)

    def greeks(
        self,
        S: ArrayLike,
        K: ArrayLike,
        T: ArrayLike,
        r: ArrayLike,
        sigma: ArrayLike,
        call_put: CallPut | ArrayLike = "call",
        *,
        q: ArrayLike | None = None,
        F: ArrayLike | None = None,
        conventions: GreeksConventions = DEFAULT_CONVENTIONS,
    ) -> GreeksCatalog:
        S_ = float(np.asarray(S, dtype=float))
        K_ = float(np.asarray(K, dtype=float))
        T_ = float(np.asarray(T, dtype=float))
        r_ = float(np.asarray(r, dtype=float))
        sig = float(np.asarray(sigma, dtype=float))
        qv = float(resolve_q(S_, T_, r_, q=q, F=F))
        cp: CallPut = "call" if _is_call(call_put) else "put"
        raw = _bump_greeks(S_, K_, T_, r_, sig, qv, cp, self.n_steps)
        return apply_conventions(raw, conventions)


def _bump_greeks(
    S: float,
    K: float,
    T: float,
    r: float,
    sigma: float,
    q: float,
    call_put: CallPut,
    n_steps: int,
    *,
    _use_cache: bool = True,
) -> dict[str, float]:
    """Raw (per 1.00, per year, spot) Greeks via CRR bump-and-revalue."""

    # The higher-order greeks below re-bump parameters the first-order suite
    # already priced: color/charm/veta reprice theta's T-hT tree, speed
    # reprices gamma's spot ladder, zomma reprices vanna's bumped-sigma
    # spot pairs, and so on. crr_price is a pure function of its scalar
    # inputs and every call site computes bumped arguments with the same
    # expressions, so caching by the exact argument tuple reuses those trees
    # bit-for-bit, with identical outputs.
    # tests/pricing/test_bump_greeks_characterization.py pins that identity
    # by comparing this path against _use_cache=False in the same process;
    # the fixed golden constants there are only a tolerance-based sanity
    # check on price and the first-order greeks, because exp/pow are not
    # bit-stable across libm/NumPy builds (and the higher-order bump ratios
    # amplify those last-bit differences past any fixed tolerance).
    cache: dict[tuple[float, ...], float] = {}

    def v(
        S_=S,
        K_=K,
        T_=T,
        r_=r,
        sig=sigma,
        q_=q,
    ) -> float:
        if not _use_cache:
            # Uncached reference for the characterization test: recompute
            # every bumped tree from scratch, as the pre-refactor code did.
            return crr_price(
                S_, K_, T_, r_, sig, call_put, q=q_, n_steps=n_steps, american=True
            )
        key = (S_, K_, T_, r_, sig, q_)
        if key not in cache:
            cache[key] = crr_price(
                S_, K_, T_, r_, sig, call_put, q=q_, n_steps=n_steps, american=True
            )
        return cache[key]

    # Spot and strike bumps must be as wide as the tree's grid. With a fixed
    # number of steps the tree price is piecewise linear in S (and in K): it
    # bends only where a terminal node crosses the strike, and those bends
    # are 2*sigma*sqrt(T/n) apart in log terms. The old bump of 1e-4*S was
    # about 70 times smaller than that, so it measured the slope of a single
    # straight piece: call gamma came out as ~0 and dual_gamma, speed,
    # zomma, color, vanna and charm were noise. A step of one bend spacing
    # turns the second difference into a hat-shaped average over the bends
    # that gives every position the same weight, so the result no longer
    # depends on where S sits between two nodes.
    #
    # The spacing depends on the sigma and T of the tree being bumped, so it
    # is worked out again for the bumped-sigma and bumped-T trees. With one
    # fixed step those trees would be slightly out of line with their own
    # grid, and vanna, zomma, charm and color would measure that drift
    # instead of the greek. The step is always taken from the base S (or K),
    # so speed's shifted gammas share it. The cap keeps S - 3h (the lowest point
    # speed reaches) positive on very coarse trees.
    #
    # Limit: on a coarse tree (the chain's 51 steps) zomma and color for a
    # contract far from the money can still be several times off, because
    # only a few terminal nodes lie past the strike. Using the base step for
    # the bumped trees does not help there and makes vanna and charm much
    # worse near the money (measured against BSM on q=0 calls), so the
    # per-tree step stays. Read those two greeks with care below ~200 steps.
    def h_grid(level: float, sig: float, T_: float) -> float:
        return max(level * min(2.0 * sig * math.sqrt(T_ / n_steps), 0.25), 1e-6)

    # Sigma, rate, dividend and time bumps stay small. The tree price is
    # smooth in each of them between the rare points where a node crosses
    # the strike, so a small bump gives the tree's own local derivative.
    # Volga, ultima and veta therefore carry the tree's discretization error
    # in sigma; a wider sigma bump only swaps that error for another one, so
    # it is not a fix (measured against BSM on q=0 calls).
    hs = max(1e-4 * sigma, 1e-6)
    hr = 1e-5
    hq = 1e-5
    hT = max(min(1e-4 * T, T * 0.05), 1e-8)
    t_minus = T - hT
    if t_minus <= 0:
        t_minus = T * 0.5
        hT = T - t_minus

    base = {"S_": S, "K_": K, "T_": T, "r_": r, "sig": sigma, "q_": q}

    def spot_ladder(**kw: float) -> tuple[float, Any]:
        # Every spot point is S + k*h for a whole k, written as one
        # expression, so the points that delta, gamma and speed share are
        # bit-identical and come from the cache. (S + h) + h is not always
        # S + 2h in floating point.
        args = {**base, **kw}
        h = h_grid(S, args["sig"], args["T_"])

        def at(k: int) -> float:
            return v(**{**args, "S_": S + k * h})

        return h, at

    def delta_at(**kw: float) -> float:
        # Five points, like gamma: with a step one tree node wide, the
        # three-point difference is biased by about h^2/6 * speed, which
        # is visible at the money on the chain's 51-step tree. The extra
        # points at +-2h are the ones gamma prices anyway, so no new trees.
        h, at = spot_ladder(**kw)
        return (-at(2) + 8.0 * at(1) - 8.0 * at(-1) + at(-2)) / (12.0 * h)

    def gamma_at(shift: int = 0, **kw: float) -> float:
        # Five points: the hat averages at h and at 2h, combined so a smooth
        # price is exact up to fourth order. With a step this wide, the
        # three-point stencil's h^2 error would be visible. ``shift`` moves
        # the centre by whole steps, for speed.
        h, at = spot_ladder(**kw)
        c = shift
        return (
            -at(c + 2) + 16.0 * at(c + 1) - 30.0 * at(c) + 16.0 * at(c - 1) - at(c - 2)
        ) / (12.0 * h * h)

    def vega_at(**kw: float) -> float:
        args = {**base, **kw}
        sig0 = args["sig"]
        return (v(**{**args, "sig": sig0 + hs}) - v(**{**args, "sig": sig0 - hs})) / (2.0 * hs)

    def rho_at(sig: float) -> float:
        return (v(sig=sig, r_=r + hr) - v(sig=sig, r_=r - hr)) / (2.0 * hr)

    px = v()
    hS = h_grid(S, sigma, T)
    delta = delta_at()
    gamma = gamma_at()

    hK = h_grid(K, sigma, T)
    # dual_gamma uses the plain 3-point stencil (gamma uses 5 points), so on
    # a 51-step tree it reads about 1.5-3% low. It is only used when
    # conventions.gamma_kind is "dual" (not the default), and a wider stencil
    # would cost two more trees per contract.
    kp, km = v(K_=K + hK), v(K_=K - hK)
    dual_delta = (kp - km) / (2.0 * hK)
    dual_gamma = (kp - 2.0 * px + km) / (hK**2)

    sp, sm = v(sig=sigma + hs), v(sig=sigma - hs)
    vega = (sp - sm) / (2.0 * hs)
    volga = (sp - 2.0 * px + sm) / (hs**2)
    vanna = (delta_at(sig=sigma + hs) - delta_at(sig=sigma - hs)) / (2.0 * hs)

    theta = (v(T_=t_minus) - px) / hT

    rho = (v(r_=r + hr) - v(r_=r - hr)) / (2.0 * hr)
    rho_dividend = (v(q_=q + hq) - v(q_=q - hq)) / (2.0 * hq)

    charm = (delta_at(T_=t_minus) - delta) / hT
    veta = (vega_at(T_=t_minus) - vega) / hT
    color = (gamma_at(T_=t_minus) - gamma) / hT
    speed = (gamma_at(1) - gamma_at(-1)) / (2.0 * hS)
    zomma = (gamma_at(sig=sigma + hs) - gamma_at(sig=sigma - hs)) / (2.0 * hs)
    vera = (rho_at(sigma + hs) - rho_at(sigma - hs)) / (2.0 * hs)
    ultima = (vega_at(sig=sigma + hs) - 2.0 * vega + vega_at(sig=sigma - hs)) / (hs**2)
    # Keep the sign at a zero price, as bsm.raw_greeks does: a zero-priced
    # put tends to -inf, not +inf. A bumped delta of exactly 0.0 carries no
    # sign (deep-OTM: center and both bumps all price to 0.0), so fall back
    # to the option side.
    if px == 0.0:
        sign = delta if delta != 0.0 else (-1.0 if call_put == "put" else 1.0)
        elasticity = math.copysign(float("inf"), sign)
    else:
        elasticity = delta * S / px

    return {
        "price": px,
        "delta": delta,
        "dual_delta": dual_delta,
        "vega": vega,
        "theta": theta,
        "rho": rho,
        "rho_dividend": rho_dividend,
        "gamma": gamma,
        "dual_gamma": dual_gamma,
        "vanna": vanna,
        "volga": volga,
        "charm": charm,
        "veta": veta,
        "vera": vera,
        "speed": speed,
        "zomma": zomma,
        "color": color,
        "ultima": ultima,
        "elasticity": elasticity,
    }
