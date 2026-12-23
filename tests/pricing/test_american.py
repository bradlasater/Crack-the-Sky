"""American CRR bump-and-revalue vs European in the zero-early-exercise limit.

Deep OTM short-dated puts are excepted: the tree is noisy near zero value.
"""

from __future__ import annotations

import pytest

from pricing.bsm import price as bsm_price
from pricing.conventions import GREEK_NAMES, GreeksConventions
from pricing.engine import AmericanCRR, EuropeanBSM, crr_price

CONV = GreeksConventions(
    vega_unit="per_1.00",
    theta_unit="per_year",
    delta_kind="spot",
    gamma_kind="spot",
)
EURO = EuropeanBSM()
AMER = AmericanCRR(n_steps=401)


def test_american_call_q0_matches_european() -> None:
    """American call with q=0 is never exercised early."""
    S, K, T, r, sig = 100.0, 100.0, 0.5, 0.05, 0.20
    euro = bsm_price(S, K, T, r, sig, "call", q=0.0)
    tree_am = crr_price(S, K, T, r, sig, "call", q=0.0, n_steps=801, american=True)
    tree_eu = crr_price(S, K, T, r, sig, "call", q=0.0, n_steps=801, american=False)
    assert tree_am == pytest.approx(tree_eu, rel=1e-10, abs=1e-12)
    assert tree_am == pytest.approx(euro, rel=2e-3, abs=1e-3)


def test_american_put_has_early_exercise_premium() -> None:
    S, K, T, r, sig = 100.0, 100.0, 1.0, 0.08, 0.20
    euro = bsm_price(S, K, T, r, sig, "put", q=0.0)
    amer = crr_price(S, K, T, r, sig, "put", q=0.0, n_steps=401, american=True)
    assert amer > euro + 0.01


def test_engine_greeks_names() -> None:
    cat = AMER.greeks(100, 100, 0.5, 0.05, 0.2, "call", q=0.0, conventions=CONV)
    for name in GREEK_NAMES:
        val = getattr(cat, name)
        assert val == val  # not NaN


def test_american_call_q0_greeks_near_european() -> None:
    S, K, T, r, sig = 100.0, 100.0, 0.5, 0.05, 0.20
    am = AMER.greeks(S, K, T, r, sig, "call", q=0.0, conventions=CONV)
    eu = EURO.greeks(S, K, T, r, sig, "call", q=0.0, conventions=CONV)
    assert am.price == pytest.approx(eu.price, rel=5e-3)
    assert am.delta == pytest.approx(eu.delta, rel=5e-2, abs=1e-3)
    assert am.vega == pytest.approx(eu.vega, rel=8e-2, abs=1e-2)


# (S, K, T, r, sigma): ATM 30d is the case from the B1 finding (CRR call
# gamma -5e-12 against BSM 0.0116); the rest cover OTM, ITM, short and long.
_Q0_CALLS = [
    (100.0, 100.0, 30 / 365, 0.04, 0.20),
    (592.31, 590.0, 32 / 365, 0.043, 0.185),
    (592.31, 650.0, 180 / 365, 0.043, 0.19),
    (592.31, 550.0, 1.0, 0.043, 0.20),
    (592.31, 600.0, 7 / 365, 0.043, 0.15),
    (592.31, 560.0, 45 / 365, 0.043, 0.25),
]

# Relative tolerance per greek at 401 steps. A q=0 American call is never
# exercised early, so the tree and BSM value the same claim and the only gap
# is the tree's discretization (price error ~1e-3 relative here). The spot
# greeks were 100% off (gamma ~0, speed/zomma/color ~1e4x) with bumps
# smaller than the node spacing. Measured worst cases after the fix: gamma
# 0.6%, vanna 1.2%, speed 1.8%, charm 9.7% (1y ITM), zomma 13% and color 17%
# (6m OTM); the bands sit above those, far below the old errors. Volga, ultima and veta are left out on
# purpose: they are smooth-in-sigma tree values whose discretization error
# no bump size removes (see the comment in pricing.engine._bump_greeks).
_Q0_CALL_TOL = {
    "delta": 5e-3,
    "dual_delta": 5e-3,
    "gamma": 2e-2,
    "dual_gamma": 2e-2,
    "vanna": 5e-2,
    "charm": 1.5e-1,
    "speed": 5e-2,
    "zomma": 2.5e-1,
    "color": 2.5e-1,
    "vega": 3e-2,
    "theta": 3e-2,
    "rho": 1e-2,
}


@pytest.mark.parametrize("case", _Q0_CALLS)
def test_crr_spot_greeks_match_bsm_for_a_q0_call(case: tuple) -> None:
    """B1: the tree's bump greeks must agree with BSM where the claims agree.

    The spot and strike bumps used to be 1e-4*S, about 70 times smaller than
    the tree's node spacing. The tree price is piecewise linear between
    nodes, so a second difference that small sees one straight piece:
    gamma ~ 0 for a call, and dual_gamma, speed, zomma, color, vanna and
    charm were noise built on it.
    """
    S, K, T, r, sig = case
    am = AMER.greeks(S, K, T, r, sig, "call", q=0.0, conventions=CONV)
    eu = EURO.greeks(S, K, T, r, sig, "call", q=0.0, conventions=CONV)
    for name, rel in _Q0_CALL_TOL.items():
        got, want = float(getattr(am, name)), float(getattr(eu, name))
        assert got == pytest.approx(want, rel=rel), (
            f"{name}: tree {got:.6g} vs BSM {want:.6g} (rel tol {rel})"
        )


@pytest.mark.parametrize("case", _Q0_CALLS)
def test_chain_depth_crr_gamma_matches_bsm_for_a_q0_call(case: tuple) -> None:
    """The chain prices SPY on 51 steps (``CHAIN_CRR_STEPS``), and that is
    the ``own_gamma`` it stores. Worst measured error there is 1.5%."""
    S, K, T, r, sig = case
    am = AmericanCRR(n_steps=51).greeks(S, K, T, r, sig, "call", q=0.0, conventions=CONV)
    eu = EURO.greeks(S, K, T, r, sig, "call", q=0.0, conventions=CONV)
    assert am.gamma == pytest.approx(eu.gamma, rel=3e-2)
    assert am.delta == pytest.approx(eu.delta, rel=3e-2)


_NEAR_MONEY_Q0_CALLS = [
    (592.31, 590.0, 32 / 365, 0.043, 0.185),
    (100.0, 100.0, 30 / 365, 0.04, 0.20),
    (592.31, 600.0, 7 / 365, 0.043, 0.15),
    (100.0, 100.0, 0.5, 0.05, 0.20),
]


@pytest.mark.parametrize("case", _NEAR_MONEY_Q0_CALLS)
def test_chain_depth_crr_mixed_greeks_match_bsm_near_the_money(case: tuple) -> None:
    """At the chain's 51 steps the mixed greeks hold near the money.

    Worst measured errors: charm 4.7%, vanna 2.7%, zomma and color 0.8%. Far from the
    money a 51-step tree has only a few nodes past the strike, so zomma and
    color are not usable there (see ``_bump_greeks``); this test pins only
    the cases where they are.
    """
    S, K, T, r, sig = case
    am = AmericanCRR(n_steps=51).greeks(S, K, T, r, sig, "call", q=0.0, conventions=CONV)
    eu = EURO.greeks(S, K, T, r, sig, "call", q=0.0, conventions=CONV)
    for name, rel in (("charm", 7e-2), ("zomma", 3e-2), ("color", 3e-2), ("vanna", 5e-2)):
        got, want = float(getattr(am, name)), float(getattr(eu, name))
        assert got == pytest.approx(want, rel=rel), (
            f"{name}: tree {got:.6g} vs BSM {want:.6g} (rel tol {rel})"
        )


def test_crr_put_gamma_converges_with_steps() -> None:
    """Early exercise adds bends that are not on the node grid; the put's
    gamma must still be a stable number, not one that jumps with n."""
    S, K, T, r, sig = 100.0, 100.0, 30 / 365, 0.04, 0.20
    coarse = AmericanCRR(n_steps=51).greeks(S, K, T, r, sig, "put", q=0.0, conventions=CONV)
    fine = AmericanCRR(n_steps=801).greeks(S, K, T, r, sig, "put", q=0.0, conventions=CONV)
    euro = EURO.greeks(S, K, T, r, sig, "put", q=0.0, conventions=CONV)
    assert coarse.gamma == pytest.approx(fine.gamma, rel=3e-2)
    # An ATM 30-day put carries little early-exercise value, so its gamma
    # sits close to the European one (the old bumps gave 0.0015 here).
    assert fine.gamma == pytest.approx(euro.gamma, rel=3e-2)


def test_deep_otm_short_put_excepted_from_tight_match() -> None:
    """Document the exception: do not require American ≈ European here."""
    S, K, T, r, sig = 100.0, 50.0, 7 / 365, 0.05, 0.20
    euro = float(bsm_price(S, K, T, r, sig, "put", q=0.0))
    amer = crr_price(S, K, T, r, sig, "put", q=0.0, n_steps=201, american=True)
    assert euro >= 0.0 and amer >= 0.0
    assert euro < 0.05 and amer < 0.05


def test_zero_price_elasticity_keeps_the_put_sign(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same rule as bsm.raw_greeks: a zero-priced put tends to -inf, not +inf.

    A real tree prices a deep-OTM put to exactly 0 with an exactly-0 bumped
    delta (both bumps are also 0), which carries no sign. Stub the pricer so
    the center value is 0 while the down-bump is positive: delta < 0 must
    then yield -inf.
    """
    import pricing.engine as eng_mod

    def zero_at_center(S_, K_, T_, r_, sigma_, call_put, *, q, n_steps, american):  # noqa: ANN001, ANN202
        return 0.0 if S_ >= 100.0 else 0.5 * (100.0 - S_)

    monkeypatch.setattr(eng_mod, "crr_price", zero_at_center)
    cat = eng_mod.AmericanCRR(n_steps=21).greeks(
        100.0, 50.0, 0.5, 0.05, 0.2, "put", q=0.0, conventions=CONV
    )
    assert cat.price == 0.0
    assert cat.delta < 0.0
    assert cat.elasticity == -float("inf")


def test_zero_price_zero_delta_elasticity_uses_the_option_side(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real deep-OTM case: center and both bumped prices are all exactly
    0.0, so delta is +0.0 and carries no sign. The sign must come from the
    option side: put -> -inf, call -> +inf."""
    import pricing.engine as eng_mod

    def zero_everywhere(S_, K_, T_, r_, sigma_, call_put, *, q, n_steps, american):  # noqa: ANN001, ANN202
        return 0.0

    monkeypatch.setattr(eng_mod, "crr_price", zero_everywhere)
    engine = eng_mod.AmericanCRR(n_steps=21)
    put = engine.greeks(100.0, 50.0, 0.5, 0.05, 0.2, "put", q=0.0, conventions=CONV)
    call = engine.greeks(100.0, 150.0, 0.5, 0.05, 0.2, "call", q=0.0, conventions=CONV)
    assert put.price == 0.0 and put.delta == 0.0
    assert put.elasticity == -float("inf")
    assert call.price == 0.0 and call.delta == 0.0
    assert call.elasticity == float("inf")


_ATM_LONG_Q0_CALLS = [
    (600.0, 600.0, 1.0, 0.04, 0.20),
    (600.0, 600.0, 2.0, 0.04, 0.20),
    (600.0, 600.0, 2.5, 0.04, 0.30),
]


@pytest.mark.parametrize("case", _ATM_LONG_Q0_CALLS)
def test_chain_depth_crr_atm_delta_is_close_to_bsm(case: tuple) -> None:
    """ATM delta on the chain's 51-step tree stays within 0.0015 of BSM.

    The spot step is one tree node wide, which is large on a coarse tree.
    A three-point difference over that step is biased low at the money by
    about step^2 / 6 * speed (0.0024 to 0.0040 on these cases). The
    five-point formula, on the same tree prices gamma already uses,
    removes most of that error.
    """
    S, K, T, r, sig = case
    am = AmericanCRR(n_steps=51).greeks(S, K, T, r, sig, "call", q=0.0, conventions=CONV)
    eu = EURO.greeks(S, K, T, r, sig, "call", q=0.0, conventions=CONV)
    assert abs(am.delta - eu.delta) < 1.5e-3
