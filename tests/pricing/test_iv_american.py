"""American IV inversion: round-trip, fail-loud, never NaN.

The European suite is in ``test_iv.py``; this covers what early exercise
changes -- the bounds, the CRR-only vol floor, and the fact that a price at
intrinsic carries no volatility at all.
"""

from __future__ import annotations

import itertools
import math

import pytest

from pricing.bsm import price as bsm_price
from pricing.engine import crr_price
from pricing.iv import (
    BelowIntrinsicError,
    american_bounds,
    crr_vol_floor,
    implied_vol,
    implied_vol_american,
)

S0 = 100.0
R = 0.05
STEPS = 401


def _amer(
    K: float, T: float, sigma: float, cp: str, *, q: float = 0.0, n_steps: int = STEPS
) -> float:
    return crr_price(S0, K, T, R, sigma, cp, q=q, n_steps=n_steps, american=True)


# ---------------------------------------------------------------------------
# Round-trip
# ---------------------------------------------------------------------------

GRID = list(itertools.product([0.85, 0.95, 1.0, 1.05, 1.15], [7, 30, 180], [0.10, 0.25, 0.60]))


@pytest.mark.parametrize("moneyness,dte,sigma", GRID)
@pytest.mark.parametrize("call_put", ["call", "put"])
def test_round_trip_recovers_sigma(moneyness: float, dte: int, sigma: float, call_put: str) -> None:
    """Price at sigma, invert, get sigma back -- wherever a price can say so.

    Skips the strikes whose price sits on the intrinsic floor: an American
    option optimally exercised now is worth the same at every sigma, so there
    is nothing to recover. That case is asserted directly further down.
    """
    K = S0 * moneyness
    T = dte / 365.0
    px = _amer(K, T, sigma, call_put)
    lower, _ = american_bounds(S0, K, T, R, call_put, q=0.0)
    if px - lower <= 1e-6:
        pytest.skip("no time value at this strike; not invertible at any sigma")
    got = implied_vol_american(px, S0, K, T, R, call_put, q=0.0, n_steps=STEPS)
    assert got == pytest.approx(sigma, abs=1e-5)


def test_round_trip_holds_with_a_dividend_yield() -> None:
    """q > 0 is what makes an American *call* worth exercising early."""
    K, T, sigma = 100.0, 0.75, 0.28
    px = _amer(K, T, sigma, "call", q=0.03)
    got = implied_vol_american(px, S0, K, T, R, "call", q=0.03, n_steps=STEPS)
    assert got == pytest.approx(sigma, abs=1e-5)


# ---------------------------------------------------------------------------
# Cross-checks against the European solver
# ---------------------------------------------------------------------------


def test_american_call_without_dividends_matches_european_iv() -> None:
    """An American call with q=0 is never exercised early, so the two agree.

    The sharpest available reference: it pins the American solver against the
    independent closed-form inversion rather than against itself.
    """
    K, T, sigma = 100.0, 0.5, 0.20
    px = _amer(K, T, sigma, "call", q=0.0, n_steps=801)
    amer = implied_vol_american(px, S0, K, T, R, "call", q=0.0, n_steps=801)
    euro = implied_vol(px, S0, K, T, R, "call", q=0.0)
    assert amer == pytest.approx(euro, abs=1e-3)
    assert amer == pytest.approx(sigma, abs=1e-5)


def test_european_invert_of_an_american_put_overstates_sigma() -> None:
    """The bug this solver exists to fix, stated as a test.

    An American put is worth more than the European one at the same sigma, so
    feeding its price to the European inverter buys the early-exercise premium
    with volatility that is not there.
    """
    K, T, sigma = 100.0, 1.0, 0.20
    px = _amer(K, T, sigma, "put", q=0.0, n_steps=801)
    assert px > bsm_price(S0, K, T, R, sigma, "put", q=0.0)

    amer = implied_vol_american(px, S0, K, T, R, "put", q=0.0, n_steps=801)
    euro = implied_vol(px, S0, K, T, R, "put", q=0.0)
    assert amer == pytest.approx(sigma, abs=1e-5)
    assert euro > amer + 0.005


# ---------------------------------------------------------------------------
# The tree is part of the answer
# ---------------------------------------------------------------------------


def test_sigma_converges_as_the_tree_refines() -> None:
    K, T, sigma = 100.0, 0.5, 0.30
    coarse = implied_vol_american(
        _amer(K, T, sigma, "put", n_steps=401), S0, K, T, R, "put", q=0.0, n_steps=401
    )
    fine = implied_vol_american(
        _amer(K, T, sigma, "put", n_steps=801), S0, K, T, R, "put", q=0.0, n_steps=801
    )
    assert coarse == pytest.approx(sigma, abs=1e-5)
    assert fine == pytest.approx(sigma, abs=1e-5)


def test_n_steps_must_match_the_tree_that_made_the_price() -> None:
    """Why from_market passes the engine's own step count.

    Invert an 801-step price on a 401-step tree and sigma moves by far more
    than the solver's tolerance -- the discretisation error, not solver error.
    """
    K, T, sigma = 100.0, 0.5, 0.30
    px = _amer(K, T, sigma, "put", n_steps=801)
    matched = implied_vol_american(px, S0, K, T, R, "put", q=0.0, n_steps=801)
    mismatched = implied_vol_american(px, S0, K, T, R, "put", q=0.0, n_steps=401)
    assert matched == pytest.approx(sigma, abs=1e-5)
    assert abs(mismatched - sigma) > 1e-5


def test_vol_floor_keeps_the_tree_arbitrage_free() -> None:
    """Below |r-q|*sqrt(dt) the CRR tree raises; the search must start above it."""
    T, n = 0.25, 51
    floor = crr_vol_floor(T, R, 0.0, n)
    boundary = abs(R - 0.0) * math.sqrt(T / n)
    assert floor == pytest.approx(1.5 * boundary)
    assert floor > boundary
    # The floor is priceable; meaningfully under it, the tree refuses.
    assert _amer(100.0, T, floor, "put", n_steps=n) >= 0.0
    with pytest.raises(ValueError, match="not arbitrage-free"):
        crr_price(S0, 100.0, T, R, floor / 100.0, "put", q=0.0, n_steps=n, american=True)


# ---------------------------------------------------------------------------
# Bounds and the zero boundary
# ---------------------------------------------------------------------------


def test_american_bounds_are_not_the_european_ones() -> None:
    """Undiscounted intrinsic below, and K (not Ke^-rT) above, for a put."""
    K, T = 120.0, 1.0
    lower, upper = american_bounds(S0, K, T, R, "put", q=0.0)
    assert lower == pytest.approx(K - S0)  # exercise now
    assert upper == pytest.approx(K)  # undiscounted
    assert upper > K * math.exp(-R * T)  # strictly above the European cap


def test_price_at_intrinsic_returns_zero_not_an_error() -> None:
    """A deep ITM American put is exercised now, so no sigma reproduces it."""
    K, T = 130.0, 0.25
    px = _amer(K, T, 0.20, "put")
    assert px == pytest.approx(K - S0)
    assert implied_vol_american(px, S0, K, T, R, "put", q=0.0, n_steps=STEPS) == 0.0


@pytest.mark.parametrize(
    "price,call_put,match",
    [
        (130.0, "put", "above max bound"),  # a put cannot exceed K=120
        (101.0, "call", "above max bound"),  # a call cannot exceed S
        (-1.0, "put", "is negative"),
        (float("nan"), "put", "non-finite"),
    ],
)
def test_fails_loud_never_nan(price: float, call_put: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        implied_vol_american(price, S0, 120.0, 1.0, R, call_put, q=0.0, n_steps=51)


def test_rejects_a_price_below_intrinsic() -> None:
    K, T = 130.0, 0.25
    with pytest.raises(BelowIntrinsicError, match="below intrinsic bound"):
        implied_vol_american(K - S0 - 1.0, S0, K, T, R, "put", q=0.0, n_steps=STEPS)


def test_american_put_accepts_price_above_discounted_strike() -> None:
    """A price in (Ke^{-rT}, K] is above the European cap but at or under K."""
    K, T = 120.0, 1.0
    disc_k = K * math.exp(-R * T)
    px = 0.5 * (disc_k + K)
    assert disc_k < px < K
    # Not just "no above-max error": the price is reachable on the tree, so
    # the solver returns a vol that reprices it.
    sigma = implied_vol_american(px, S0, K, T, R, "put", q=0.0, n_steps=51)
    assert math.isfinite(sigma) and sigma > 0.0
    back = crr_price(S0, K, T, R, sigma, "put", q=0.0, n_steps=51, american=True)
    assert back == pytest.approx(px, abs=1e-4)


def test_american_call_accepts_price_above_discounted_spot() -> None:
    """A price in (Se^{-qT}, S] is above the European cap but at or under S."""
    K, T, q = 80.0, 1.0, 0.20
    disc_s = S0 * math.exp(-q * T)
    px = 0.5 * (disc_s + S0)
    assert disc_s < px < S0
    sigma = implied_vol_american(px, S0, K, T, 0.01, "call", q=q, n_steps=51)
    assert math.isfinite(sigma) and sigma > 0.0
    back = crr_price(S0, K, T, 0.01, sigma, "call", q=q, n_steps=51, american=True)
    assert back == pytest.approx(px, abs=1e-4)


def test_american_call_dividend_floor_is_undiscounted_intrinsic() -> None:
    """High q: S-K beats the European floor, so a price in between is below intrinsic."""
    S, K, T, r, q = 100.0, 80.0, 1.0, 0.01, 0.20
    euro = max(S * math.exp(-q * T) - K * math.exp(-r * T), 0.0)
    assert euro < 10.0 < (S - K)
    with pytest.raises(BelowIntrinsicError, match="below intrinsic"):
        implied_vol_american(10.0, S, K, T, r, "call", q=q, n_steps=51)


def test_american_put_floor_includes_european_bound() -> None:
    """r=0, q>0: Ke^{-rT} - Se^{-qT} beats K-S."""
    S, K, T, r, q = 100.0, 120.0, 1.0, 0.0, 0.05
    euro = max(K * math.exp(-r * T) - S * math.exp(-q * T), 0.0)
    assert (K - S) < 22.0 < euro
    with pytest.raises(BelowIntrinsicError, match="below intrinsic"):
        implied_vol_american(22.0, S, K, T, r, "put", q=q, n_steps=51)


def test_round_trip_american_via_forward() -> None:
    K, T, sigma, q = 100.0, 0.5, 0.28, 0.03
    F = S0 * math.exp((R - q) * T)
    px = _amer(K, T, sigma, "put", q=q, n_steps=51)
    got = implied_vol_american(px, S0, K, T, R, "put", F=F, n_steps=51)
    assert got == pytest.approx(sigma, abs=1e-5)


@pytest.mark.parametrize("bad", [0, 1])
def test_rejects_a_degenerate_tree(bad: int) -> None:
    with pytest.raises(ValueError, match="n_steps must be >= 2"):
        implied_vol_american(5.0, S0, 100.0, 0.5, R, "put", q=0.0, n_steps=bad)


def test_price_no_vol_can_reach_fails_on_the_bracket_not_nan() -> None:
    """Under the American cap S but above the tree price at the 10.0 vol
    ceiling: there is no sign change to bracket, and the solver says so."""
    K, T = 100.0, 1.0
    ceiling_px = crr_price(S0, K, T, R, 10.0, "call", q=0.0, n_steps=51, american=True)
    target = 99.99999
    assert ceiling_px < target < S0
    with pytest.raises(ValueError) as exc:
        implied_vol_american(target, S0, K, T, R, "call", q=0.0, n_steps=51)
    msg = str(exc.value)
    assert msg.startswith("implied vol bracket does not change sign (price=99.99999, ")
    assert f"model[{crr_vol_floor(T, R, 0.0, 51)}]=" in msg
    assert "model[10.0]=" in msg
