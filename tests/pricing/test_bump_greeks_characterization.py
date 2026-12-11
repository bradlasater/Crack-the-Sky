"""Characterization tests for AmericanCRR.greeks().

The bump-and-revalue suite in ``pricing.engine._bump_greeks`` feeds the drift
canary, so the shared-bump performance refactor was only allowed to land if
every output float stayed identical. Two pins:

* ``test_cached_matches_uncached_bit_for_bit`` — the characterization
  proper. The cached path must produce bit-identical output to the same
  computation with the cache disabled (``_use_cache=False``), in the same
  process. crr_price is deterministic, so exact equality is the right bar
  and holds on any CPU/OS/NumPy build.
* ``test_greeks_golden_values`` — a tolerance-based sanity check against
  fixed values. They were first captured from the pre-refactor
  implementation on 2026-09-07 (43 tree evaluations per greeks() call) and
  regenerated on 2026-12-10 when the spot and strike bumps were widened to
  the tree's node spacing (B1 in the quality-pass plan). The old values
  pinned the bug: call gamma of ~1e-11 instead of ~0.012. Delta, vanna,
  charm and elasticity were regenerated once more that day, when delta moved
  to the same five-point stencil as gamma. Only the price,
  the first-order greeks and the spot-ladder greeks are pinned (rel=1e-8):
  the other higher-order bump ratios divide last-bit exp/pow differences by
  tiny sigma or time steps, so their fixed constants are not portable across
  libm/NumPy builds at any meaningful tolerance. See STABLE_GOLDEN_NAMES
  below.
"""

from __future__ import annotations

import pytest

from pricing.conventions import GreeksConventions
from pricing.engine import AmericanCRR

CONV = GreeksConventions(
    vega_unit="per_1.00",
    theta_unit="per_year",
    delta_kind="spot",
    gamma_kind="spot",
)
AMER = AmericanCRR(n_steps=401)

# (S, K, T, r, sigma, call_put, q) — SPY-flavoured representative contracts,
# plus a q=0 ATM put (early-exercise premium) and a deep-OTM zero-price put
# (elasticity's copysign(inf) branch).
CASES = [
    (592.31, 590.0, 32 / 365, 0.043, 0.185, "call", 0.013),  # ATM call
    (592.31, 590.0, 32 / 365, 0.043, 0.185, "put", 0.013),  # ATM put
    (592.31, 500.0, 7 / 365, 0.043, 0.22, "put", 0.013),  # short OTM put
    (592.31, 650.0, 180 / 365, 0.043, 0.19, "call", 0.013),  # long OTM call
    (592.31, 550.0, 1.0, 0.043, 0.20, "call", 0.013),  # 1y ITM call
    (100.0, 100.0, 0.5, 0.05, 0.20, "put", 0.0),  # q=0 ATM put
    (592.31, 300.0, 3 / 365, 0.043, 0.30, "put", 0.013),  # zero-price branch
]

GOLDEN: list[dict[str, str]] = [
    {
        "price": "0x1.dd0882aa61b94p+3",
        "delta": "0x1.1d87cb1209709p-1",
        "dual_delta": "-0x1.11b322c033f51p-1",
        "vega": "0x1.140cb75d43ab6p+6",
        "theta": "-0x1.4855bca5b1e27p+6",
        "rho": "0x1.ba6eb332a5387p+4",
        "rho_dividend": "-0x1.cf57ed8711f37p+4",
        "gamma": "0x1.8d4601f6907e7p-7",
        "dual_gamma": "0x1.914ed983520e5p-7",
        "vanna": "-0x1.905a0bcc8c15ap-3",
        "volga": "0x1.9102eceba2ad3p+1",
        "charm": "-0x1.3fba86663da80p-9",
        "veta": "-0x1.86761af8e3b74p+8",
        "vera": "-0x1.0330930862045p+4",
        "speed": "-0x1.391292c85495fp-14",
        "zomma": "-0x1.09bc107fc89aap-4",
        "color": "0x1.1d06ed923ec79p-4",
        "ultima": "-0x1.bb4626f6bd97bp+5",
        "elasticity": "0x1.6287a5e40107cp+4",
    },
    {
        "price": "0x1.64b94597498c6p+3",
        "delta": "-0x1.c905074eeca6dp-2",
        "dual_delta": "0x1.de31922319c4bp-2",
        "vega": "0x1.140d33bf25eb5p+6",
        "theta": "-0x1.074e212a68118p+6",
        "rho": "-0x1.41c6a71cc1788p+4",
        "rho_dividend": "0x1.3624b6c7edc68p+4",
        "gamma": "0x1.94fa426dd5206p-7",
        "dual_gamma": "0x1.98fe6336549bdp-7",
        "vanna": "-0x1.53f9ea3a99bccp-3",
        "volga": "0x1.5d62da48e8a91p+1",
        "charm": "0x1.b0189209389b8p-6",
        "veta": "-0x1.876397af335a4p+8",
        "vera": "-0x1.9d237a29a21bbp+3",
        "speed": "-0x1.5cc5d1f542943p-14",
        "zomma": "-0x1.1470d9c7382cfp-4",
        "color": "0x1.1ae61997275ebp-4",
        "ultima": "-0x1.9f37f296d604ep+5",
        "elasticity": "-0x1.7b6be82cc4e2ep+4",
    },
    {
        "price": "0x1.d060c612fba7ap-26",
        "delta": "-0x1.3661074e797abp-27",
        "dual_delta": "0x1.87c25f664e4edp-27",
        "vega": "0x1.daac017cf6d3dp-19",
        "theta": "-0x1.51b3477f491e3p-16",
        "rho": "-0x1.ade9566138247p-24",
        "rho_dividend": "0x1.abb749500d61bp-24",
        "gamma": "0x1.9756079e73904p-29",
        "dual_gamma": "0x1.261aaada970b3p-28",
        "vanna": "-0x1.2b9300e4e6f64p-20",
        "volga": "0x1.cc2c4b84c7d6fp-19",
        "charm": "0x1.aa2cfcae37e8dp-18",
        "veta": "-0x1.8697bca8ad0a3p-14",
        "vera": "-0x1.a186adcc81107p-17",
        "speed": "-0x1.10fcda79bb33bp-30",
        "zomma": "0x1.6f76714778b98p-22",
        "color": "-0x1.054f4144ad83ap-19",
        "ultima": "-0x1.d5d4c3a0683eap-8",
        "elasticity": "-0x1.8be2ba10f9a84p+7",
    },
    {
        "price": "0x1.c2f399ec5b38dp+3",
        "delta": "0x1.3363299954000p-2",
        "dual_delta": "-0x1.025304d3d6e01p-2",
        "vega": "0x1.1fdd79979e4d5p+7",
        "theta": "-0x1.039ba38e9c2ddp+5",
        "rho": "0x1.429f80e21098cp+6",
        "rho_dividend": "-0x1.5e6be3cbcba9fp+6",
        "gamma": "0x1.1f4fe0b54973fp-8",
        "dual_gamma": "0x1.dca28b1569f45p-9",
        "vanna": "0x1.301475f2e64b2p+0",
        "volga": "-0x1.bc7d7265a52b3p+6",
        "charm": "-0x1.36195cde99d85p-2",
        "veta": "-0x1.16ed3d70ca74bp+7",
        "vera": "0x1.143f20dcc257ep+8",
        "speed": "0x1.63deca17f49c1p-16",
        "zomma": "-0x1.ad23d37c66c3dp-7",
        "color": "0x1.0f2cc0cb68ff3p-9",
        "ultima": "0x1.a3f8b58152a35p+10",
        "elasticity": "0x1.93be3ea525ea9p+3",
    },
    {
        "price": "0x1.3c14a87fbc47fp+6",
        "delta": "0x1.72314a404b735p-1",
        "dual_delta": "-0x1.450b1bc3d2204p-1",
        "vega": "0x1.7cc32871d5e27p+7",
        "theta": "-0x1.c7d300d645600p+4",
        "rho": "0x1.5d4078d700673p+8",
        "rho_dividend": "-0x1.ac45a2ef0a29fp+8",
        "gamma": "0x1.652929c34e1b7p-9",
        "dual_gamma": "0x1.a2a7c77767f2bp-9",
        "vanna": "-0x1.59d8e18b29f40p-1",
        "volga": "0x1.d63113c3047ffp+6",
        "charm": "0x1.ce317d8e2e600p-6",
        "veta": "-0x1.5b0810873cb80p+6",
        "vera": "-0x1.2741057f89740p+9",
        "speed": "-0x1.38e6a9ef8792ep-16",
        "zomma": "-0x1.69682f55e0e31p-7",
        "color": "0x1.6cecedcb21e80p-10",
        "ultima": "-0x1.d52e24e0a667fp+10",
        "elasticity": "0x1.5adb0b15224f9p+2",
    },
    {
        "price": "0x1.2a2a06d76f120p+2",
        "delta": "-0x1.baa78aba7de4fp-2",
        "dual_delta": "0x1.ea6c229ce93b8p-2",
        "vega": "0x1.b443226a35b61p+4",
        "theta": "-0x1.e3a473fc62940p+1",
        "rho": "-0x1.0bfe5ed453fc8p+4",
        "rho_dividend": "0x1.eaebc40d3c627p+3",
        "gamma": "0x1.f8dec443906eap-6",
        "dual_gamma": "0x1.f8b3fa4b26595p-6",
        "vanna": "-0x1.7a671f21f54ffp-6",
        "volga": "0x1.841d4698127ffp-1",
        "charm": "-0x1.c5b260f0e0400p-5",
        "veta": "-0x1.a7691dd52be80p+4",
        "vera": "-0x1.31d362fce6f40p+3",
        "speed": "-0x1.2228ae83694c5p-10",
        "zomma": "-0x1.61d7feadbcacep-3",
        "color": "0x1.bd314e7ba4a60p-6",
        "ultima": "-0x1.32dd9ad8796ffp+5",
        "elasticity": "-0x1.28eb826996a51p+3",
    },
    {
        "price": "0x0.0p+0",
        "delta": "0x0.0p+0",
        "dual_delta": "0x0.0p+0",
        "vega": "0x0.0p+0",
        "theta": "0x0.0p+0",
        "rho": "0x0.0p+0",
        "rho_dividend": "0x0.0p+0",
        "gamma": "0x0.0p+0",
        "dual_gamma": "0x0.0p+0",
        "vanna": "0x0.0p+0",
        "volga": "0x0.0p+0",
        "charm": "0x0.0p+0",
        "veta": "0x0.0p+0",
        "vera": "0x0.0p+0",
        "speed": "0x0.0p+0",
        "zomma": "0x0.0p+0",
        "color": "0x0.0p+0",
        "ultima": "0x0.0p+0",
        "elasticity": "-inf",
    },
]


@pytest.mark.parametrize("case", CASES)
def test_cached_matches_uncached_bit_for_bit(case: tuple) -> None:
    """The shared-bump cache must not move a single bit.

    crr_price is a pure function of its scalar inputs, so within one process
    the cached path and the from-scratch reference must agree exactly — any
    difference means the cache reused a tree whose bump was not identical.
    """
    import pricing.engine as engine

    S, K, T, r, sig, cp, q = case
    args = (S, K, T, r, sig, q, cp, AMER.n_steps)
    cached = engine._bump_greeks(*args)
    reference = engine._bump_greeks(*args, _use_cache=False)
    assert set(cached) == set(reference)
    for name, got in cached.items():
        want = reference[name]
        assert got == want or (got != got and want != want), (
            f"{name}: cached {float.hex(got)} != uncached {float.hex(want)}"
        )


# The golden sanity check can only cover outputs whose fixed values are
# portable across libm/NumPy builds. Price and the first-order greeks
# qualify: on the CI 3.11/3.12 runners every name up to rho_dividend
# matched at rel=1e-9 (elasticity is delta*S/price and inherits their
# stability). Since the B1 fix, gamma, dual_gamma and speed qualify too:
# their steps are the tree's node spacing (h² ≈ 10 at these cases, not
# the old 3.5e-3), so a last-bit price difference stays a last-bit
# difference. With the old 1e-4*S step gamma moved by up to 0.76 relative
# between runners. The other higher-order ratios still do not qualify:
# they divide a last-bit difference by a tiny sigma or time step
# (volga/ultima: hs² ≈ 3.4e-10, an amplification of ~3e9), so no fixed
# tolerance is both portable and meaningful for them. They stay
# characterized by test_cached_matches_uncached_bit_for_bit, which is exact
# and covers every output on any build; their golden values stay in GOLDEN
# above as a record.
STABLE_GOLDEN_NAMES = (
    "price",
    "delta",
    "dual_delta",
    "vega",
    "theta",
    "rho",
    "rho_dividend",
    "elasticity",
    "gamma",
    "dual_gamma",
    "speed",
)


@pytest.mark.parametrize("case,golden", zip(CASES, GOLDEN, strict=True))
def test_greeks_golden_values(case: tuple, golden: dict[str, str]) -> None:
    """Golden values pin the stable outputs to within 1e-8 relative.

    The golden hex strings were captured on CPython 3.14; the CRR tree's
    exp/pow differ by a few ULPs across libm/NumPy builds (observed: under
    1e-9 relative on the first-order outputs across the CI 3.11/3.12
    runners, after theta's 1/hT ≈ 1e5 amplification). rel=1e-8 leaves an
    order of magnitude of headroom over that drift while still catching a
    formula-level change, which moves a greek by ~1e-4. The bit-exact
    characterization guarantee lives in
    ``test_cached_matches_uncached_bit_for_bit`` above. Exact zeros and the
    -inf elasticity branch stay pinned exactly (abs=0).
    """
    S, K, T, r, sig, cp, q = case
    cat = AMER.greeks(S, K, T, r, sig, cp, q=q, conventions=CONV)
    for name in STABLE_GOLDEN_NAMES:
        got = float(getattr(cat, name))
        want = float.fromhex(golden[name])
        assert got == pytest.approx(want, rel=1e-8, abs=0.0), (
            f"{name}: got {float.hex(got)}, golden {golden[name]}"
        )


def test_bumped_trees_are_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shared-bump cache caps tree evaluations at the 36 unique bumps.

    Without the cache each higher-order greek re-bumps from scratch: 58
    evaluations per greeks() call (43 before B1). B1 raised the cached count
    from 28 to 36: gamma became a five-point stencil on the node-spacing
    step, and the bumped-sigma and bumped-T trees now get their own spot
    step. If this count climbs again, the drift canary's dominant cost
    climbs with it.
    """
    import pricing.engine as engine

    calls = 0
    real_crr_price = engine.crr_price

    def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_crr_price(*args, **kwargs)

    monkeypatch.setattr(engine, "crr_price", counting)
    AMER.greeks(592.31, 590.0, 32 / 365, 0.043, 0.185, "call", q=0.013, conventions=CONV)
    assert calls == 36
