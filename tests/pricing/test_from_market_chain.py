"""Warehouse as-of chain: snapshot + forward → own IV → own Greeks."""

from __future__ import annotations

import math
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ingest.common import landing
from ingest.schemas import SCHEMAS
from marketdata.catalog import CatalogError, SchemaError
from marketdata.opra import parse_opra
from pricing.bsm import price as bsm_price
from pricing.engine import crr_price
from pricing.from_market import (
    CHAIN_SCHEMA,
    ChainCounts,
    ChainError,
    greeks_asof,
    index_forwards,
    latest_stamp_ns,
    main,
    year_fraction,
)
from tests.marketdata.conftest import (
    forward_row,
    partition_path,
    snapshot_row,
    write_records,
)

ET = ZoneInfo("America/New_York")
DT = date(2026, 8, 28)
ASOF = datetime(2026, 8, 28, 15, 0, tzinfo=ET)
ASOF_NS = int(ASOF.timestamp() * 1e9)
ASOF_MS = ASOF_NS // 1_000_000
R = 0.05
SPXW = "O:SPXW260918C07700000"
SPY = "O:SPY260918C00500000"
SIGMA = 0.16
F_SPX = 7700.0
S_SPY = 500.0
EXPIRY = "2026-09-18"


def _spxw_last(asof_ns: int = ASOF_NS, sigma: float = SIGMA) -> float:
    contract = parse_opra(SPXW)
    T = year_fraction(contract, asof_ns)
    S = F_SPX * math.exp(-R * T)
    return float(bsm_price(S, 7700.0, T, R, sigma, "call", q=0.0))


def _spy_last(asof_ns: int = ASOF_NS, sigma: float = SIGMA, q: float = 0.01) -> float:
    contract = parse_opra(SPY)
    T = year_fraction(contract, asof_ns)
    return float(bsm_price(S_SPY, 500.0, T, R, sigma, "call", q=q))


def _spy_last_american(
    asof_ns: int = ASOF_NS, sigma: float = SIGMA, q: float = 0.01, n_steps: int = 21
) -> float:
    """A SPY price built on the same tree that will invert it.

    SPY is American and carries a dividend yield, so its CRR price sits above
    the European one and inverting a BSM-built price on the tree returns a
    lower sigma. Where a test wants an exact round-trip it has to start from
    the tree, at the same ``n_steps`` the chain will use.
    """
    contract = parse_opra(SPY)
    T = year_fraction(contract, asof_ns)
    return float(
        crr_price(S_SPY, 500.0, T, R, sigma, "call", q=q, n_steps=n_steps, american=True)
    )


def _spy_forward(asof_ns: int = ASOF_NS, q: float = 0.01) -> float:
    contract = parse_opra(SPY)
    T = year_fraction(contract, asof_ns)
    return S_SPY * math.exp((R - q) * T)


def _spxw_snap(
    last: float,
    *,
    vendor_iv: float | None = 0.25,
    vendor_delta: float | None = 0.55,
) -> dict:
    rec = snapshot_row(
        SPXW,
        strike=7700.0,
        expiry=EXPIRY,
        underlying="SPX",
        cp="call",
        vendor_iv=vendor_iv,
        vendor_delta=vendor_delta,
    )
    rec["underlying_price"] = None
    rec["underlying_ticker"] = "I:SPX"
    rec["last_trade_price"] = last
    rec["day_close"] = last
    rec["greeks_gamma"] = 0.001
    rec["greeks_theta"] = -1.5
    rec["greeks_vega"] = 2.0
    return rec


def _spy_snap(
    last: float,
    ticker: str = SPY,
    *,
    strike: float = 500.0,
    vendor_iv: float | None = 0.25,
    vendor_delta: float | None = 0.55,
) -> dict:
    rec = snapshot_row(
        ticker,
        strike=strike,
        expiry=EXPIRY,
        underlying="SPY",
        cp="call",
        vendor_iv=vendor_iv,
        vendor_delta=vendor_delta,
    )
    rec["underlying_price"] = S_SPY
    rec["last_trade_price"] = last
    rec["day_close"] = last
    return rec


def _write(
    tmp_path: Path,
    *,
    snap: list[dict],
    fwd: list[dict],
    ms: int = ASOF_MS,
    underlying: str = "SPX",
) -> None:
    write_records(
        partition_path(
            tmp_path, "option_snapshots", DT, f"snapshot_sweep-{underlying}-{ms}.parquet"
        ),
        "option_snapshots",
        snap,
    )
    write_records(
        partition_path(
            tmp_path, "forwards", DT, f"snapshot_sweep-{underlying}-{ms}.parquet"
        ),
        "forwards",
        fwd,
    )


def test_happy_path_own_iv_and_greeks(tmp_path: Path) -> None:
    last = _spxw_last()
    _write(
        tmp_path,
        snap=[_spxw_snap(last)],
        fwd=[forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    table = greeks_asof(
        DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPXW",), crr_steps=21
    )
    assert table.schema.equals(CHAIN_SCHEMA)
    assert table.num_rows == 1
    row = table.to_pylist()[0]
    assert row["greeks_engine"] == "european_bsm"
    assert row["own_iv"] == pytest.approx(SIGMA, rel=1e-6)
    assert row["own_delta"] is not None and 0.0 < row["own_delta"] < 1.0
    assert row["own_vega"] > 0
    assert math.isfinite(row["own_iv"])
    assert row["price_source"] == "last"
    # Vendor columns are diagnostics: present, but not the sigma we used.
    assert row["vendor_iv"] == pytest.approx(0.25)
    assert row["diff_iv"] == pytest.approx(row["own_iv"] - 0.25)
    assert abs(row["own_iv"] - 0.25) > 0.01


def test_vendor_poison_does_not_change_own_iv(tmp_path: Path) -> None:
    last = _spxw_last()
    _write(
        tmp_path,
        snap=[_spxw_snap(last, vendor_iv=0.12, vendor_delta=0.4)],
        fwd=[forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    clean = greeks_asof(
        DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPXW",), crr_steps=21
    ).to_pylist()[0]
    write_records(
        partition_path(tmp_path, "option_snapshots", DT, f"snapshot_sweep-SPX-{ASOF_MS}.parquet"),
        "option_snapshots",
        [_spxw_snap(last, vendor_iv=9.99, vendor_delta=-1.0)],
    )
    poison = greeks_asof(
        DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPXW",), crr_steps=21
    ).to_pylist()[0]
    assert clean["own_iv"] == pytest.approx(poison["own_iv"], rel=1e-12)
    assert clean["own_delta"] == pytest.approx(poison["own_delta"], rel=1e-12)
    assert poison["vendor_iv"] == pytest.approx(9.99)
    assert poison["diff_iv"] == pytest.approx(poison["own_iv"] - 9.99)


def test_price_outside_bounds_raises(tmp_path: Path) -> None:
    rec = _spxw_snap(1_000_000.0)
    _write(
        tmp_path,
        snap=[rec],
        fwd=[forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    with pytest.raises(ValueError, match="above max|below intrinsic"):
        greeks_asof(DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPXW",))


def test_price_outside_bounds_cli_nonzero(tmp_path: Path) -> None:
    _write(
        tmp_path,
        snap=[_spxw_snap(1_000_000.0)],
        fwd=[forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    rc = main(
        [
            "--date",
            DT.isoformat(),
            "--asof-ns",
            str(ASOF_NS),
            "--r",
            str(R),
            "--roots",
            "SPXW",
            "--data-root",
            str(tmp_path),
        ]
    )
    assert rc == 1


def test_foreign_root_rejected(tmp_path: Path) -> None:
    last = _spy_last()
    spy = _spy_snap(last)
    foreign = snapshot_row("O:SPYL260918C00500000", strike=500.0, expiry=EXPIRY, underlying="SPYL")
    _write(
        tmp_path,
        snap=[spy, foreign],
        fwd=[forward_row(underlying="SPY", expiry=EXPIRY, forward=_spy_forward(), asof_ns=ASOF_NS)],
        underlying="SPY",
    )
    with pytest.raises(ChainError, match="SPYL|ticker_purity|foreign"):
        greeks_asof(DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPY",), crr_steps=21)


def test_foreign_root_cli_nonzero(tmp_path: Path) -> None:
    last = _spy_last()
    foreign = snapshot_row("O:SPYL260918C00500000", strike=500.0, expiry=EXPIRY, underlying="SPYL")
    _write(
        tmp_path,
        snap=[_spy_snap(last), foreign],
        fwd=[forward_row(underlying="SPY", expiry=EXPIRY, forward=_spy_forward(), asof_ns=ASOF_NS)],
        underlying="SPY",
    )
    rc = main(
        [
            "--date",
            DT.isoformat(),
            "--asof-ns",
            str(ASOF_NS),
            "--r",
            str(R),
            "--roots",
            "SPY",
            "--data-root",
            str(tmp_path),
        ]
    )
    assert rc == 1


def test_asof_picks_last_at_or_before_not_later_file(tmp_path: Path) -> None:
    early_last = _spxw_last(ASOF_NS, sigma=0.16)
    late_asof_ns = (ASOF_MS + 600_000) * 1_000_000
    late_last = _spxw_last(late_asof_ns, sigma=0.35)
    fwd = forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)
    _write(tmp_path, snap=[_spxw_snap(early_last)], fwd=[fwd], ms=ASOF_MS)
    _write(
        tmp_path,
        snap=[_spxw_snap(late_last, vendor_iv=0.35)],
        fwd=[fwd],
        ms=ASOF_MS + 600_000,
    )
    early = greeks_asof(
        DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPXW",), crr_steps=21
    ).to_pylist()[0]
    assert early["own_iv"] == pytest.approx(0.16, rel=1e-4)
    assert early["market_price"] == pytest.approx(early_last)
    later = greeks_asof(
        DT, late_asof_ns, r=R, data_root=tmp_path, roots=("SPXW",), crr_steps=21
    ).to_pylist()[0]
    assert later["own_iv"] == pytest.approx(0.35, rel=1e-4)
    assert later["market_price"] == pytest.approx(late_last)


def test_vendor_diffs_populate_when_vendor_cols_exist(tmp_path: Path) -> None:
    last = _spxw_last()
    _write(
        tmp_path,
        snap=[_spxw_snap(last, vendor_iv=0.22, vendor_delta=0.60)],
        fwd=[forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    row = greeks_asof(
        DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPXW",), crr_steps=21
    ).to_pylist()[0]
    assert row["vendor_iv"] == pytest.approx(0.22)
    assert row["vendor_delta"] == pytest.approx(0.60)
    assert row["vendor_gamma"] == pytest.approx(0.001)
    assert row["vendor_theta"] == pytest.approx(-1.5)
    assert row["vendor_vega"] == pytest.approx(2.0)
    assert row["diff_iv"] == pytest.approx(row["own_iv"] - 0.22)
    assert row["diff_delta"] == pytest.approx(row["own_delta"] - 0.60)
    assert row["diff_gamma"] == pytest.approx(row["own_gamma"] - 0.001)
    assert row["diff_theta"] == pytest.approx(
        row["own_theta"] - (-1.5) * 365.0, rel=1e-12
    )
    assert row["diff_vega"] == pytest.approx(
        row["own_vega"] - 2.0 * 100.0, rel=1e-12
    )


def test_moneyness_band_includes_the_ieee754_boundary() -> None:
    """|K/F − 1| at 5% rounds above 0.05; compare |K − F| vs pct·F."""
    from pricing.drift_check import is_atm
    from pricing.from_market import _beyond_moneyness

    assert abs(105.0 / 100.0 - 1.0) > 0.05
    assert _beyond_moneyness(105.0, 100.0, 0.05) is False
    assert _beyond_moneyness(95.0, 100.0, 0.05) is False
    assert _beyond_moneyness(105.01, 100.0, 0.05) is True
    assert _beyond_moneyness(94.99, 100.0, 0.05) is True
    assert _beyond_moneyness(100.0, 0.0, 0.05) is True
    # Same edge as the canary ATM band, so a 1.05 F row is not dropped then
    # excluded from identities.
    assert is_atm({"F": 100.0, "strike": 105.0}, 0.05) is True
    assert is_atm({"F": 100.0, "strike": 95.0}, 0.05) is True


def test_vendor_unit_constants_match_drift_check() -> None:
    """theta × 365 (per day → per year), vega × 100 (per 1% → per 1.00)."""
    from pricing.conventions import CALENDAR_DAYS_PER_YEAR
    from pricing.drift_check import VENDOR_THETA_TO_YEAR, VENDOR_VEGA_TO_PER_1
    from pricing.from_market import _VENDOR_THETA_TO_YEAR, _VENDOR_VEGA_TO_PER_1

    assert _VENDOR_THETA_TO_YEAR == VENDOR_THETA_TO_YEAR
    assert _VENDOR_VEGA_TO_PER_1 == VENDOR_VEGA_TO_PER_1
    assert _VENDOR_THETA_TO_YEAR == float(CALENDAR_DAYS_PER_YEAR) == 365.0
    assert _VENDOR_VEGA_TO_PER_1 == 100.0


def test_vendor_diffs_null_when_vendor_cols_null(tmp_path: Path) -> None:
    last = _spxw_last()
    rec = _spxw_snap(last, vendor_iv=None, vendor_delta=None)
    rec["greeks_gamma"] = None
    rec["greeks_theta"] = None
    rec["greeks_vega"] = None
    rec["implied_volatility"] = None
    _write(
        tmp_path,
        snap=[rec],
        fwd=[forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    row = greeks_asof(
        DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPXW",), crr_steps=21
    ).to_pylist()[0]
    assert row["own_iv"] == pytest.approx(SIGMA, rel=1e-6)
    assert row["vendor_iv"] is None
    assert row["diff_iv"] is None
    assert row["diff_delta"] is None


def test_spy_uses_american_crr(tmp_path: Path) -> None:
    last = _spy_last()
    _write(
        tmp_path,
        snap=[_spy_snap(last)],
        fwd=[forward_row(underlying="SPY", expiry=EXPIRY, forward=_spy_forward(), asof_ns=ASOF_NS)],
        underlying="SPY",
    )
    row = greeks_asof(
        DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPY",), crr_steps=21
    ).to_pylist()[0]
    assert row["greeks_engine"] == "american_crr"
    assert row["exercise_style"] == "american"
    assert 0.0 < row["own_delta"] < 1.0
    assert row["own_vega"] > 0
    assert math.isfinite(row["own_iv"])


def test_spy_atm_subset_is_explicit(tmp_path: Path) -> None:
    """Far SPY strikes are European when --spy-atm-pct is set; ATM stays CRR."""
    last_atm = _spy_last()
    far = "O:SPY260918C00540000"
    rec_far = _spy_snap(last_atm, ticker=far, strike=540.0)
    contract = parse_opra(far)
    T = year_fraction(contract, ASOF_NS)
    rec_far["last_trade_price"] = float(bsm_price(S_SPY, 540.0, T, R, SIGMA, "call", q=0.01))
    rec_far["day_close"] = rec_far["last_trade_price"]
    _write(
        tmp_path,
        snap=[_spy_snap(last_atm), rec_far],
        fwd=[forward_row(underlying="SPY", expiry=EXPIRY, forward=_spy_forward(), asof_ns=ASOF_NS)],
        underlying="SPY",
    )
    table = greeks_asof(
        DT,
        ASOF_NS,
        r=R,
        data_root=tmp_path,
        roots=("SPY",),
        crr_steps=21,
        spy_american_moneyness=0.05,
    )
    by_ticker = {r["ticker"]: r for r in table.to_pylist()}
    assert by_ticker[SPY]["greeks_engine"] == "american_crr"
    assert by_ticker[far]["greeks_engine"] == "european_bsm"


def test_iv_engine_tracks_the_engine_through_the_downgrade(tmp_path: Path) -> None:
    """sigma must be inverted with whatever engine reprices the row.

    _chain_engine hands a far-from-the-money SPY strike to EuropeanBSM even
    though the contract is American. If the inverter followed exercise_style
    instead, that row would be inverted on the tree and repriced in closed
    form, putting the early-exercise premium back into the reprice residual --
    which is the whole reason the American solver was wired in.
    """
    last_atm = _spy_last_american(n_steps=21)
    far = "O:SPY260918C00540000"
    rec_far = _spy_snap(last_atm, ticker=far, strike=540.0)
    contract = parse_opra(far)
    T = year_fraction(contract, ASOF_NS)
    rec_far["last_trade_price"] = float(bsm_price(S_SPY, 540.0, T, R, SIGMA, "call", q=0.01))
    rec_far["day_close"] = rec_far["last_trade_price"]
    _write(
        tmp_path,
        snap=[_spy_snap(last_atm), rec_far],
        fwd=[forward_row(underlying="SPY", expiry=EXPIRY, forward=_spy_forward(), asof_ns=ASOF_NS)],
        underlying="SPY",
    )
    table = greeks_asof(
        DT,
        ASOF_NS,
        r=R,
        data_root=tmp_path,
        roots=("SPY",),
        crr_steps=21,
        spy_american_moneyness=0.05,
    )
    by_ticker = {r["ticker"]: r for r in table.to_pylist()}
    for row in by_ticker.values():
        assert row["iv_engine"] == row["greeks_engine"], row["ticker"]
    assert by_ticker[SPY]["iv_engine"] == "american_crr"
    assert by_ticker[far]["iv_engine"] == "european_bsm"

    # Each row round-trips through its own engine: the ATM price was built on
    # the tree, the far one in closed form, and both recover SIGMA.
    assert by_ticker[SPY]["own_iv"] == pytest.approx(SIGMA, rel=1e-4)
    assert by_ticker[far]["own_iv"] == pytest.approx(SIGMA, rel=1e-6)


def test_euro_iv_pins_american_rows_back_to_the_closed_form(tmp_path: Path) -> None:
    """The A/B escape hatch reproduces the pre-solver behaviour exactly."""
    last = _spy_last_american(n_steps=21)
    _write(
        tmp_path,
        snap=[_spy_snap(last)],
        fwd=[forward_row(underlying="SPY", expiry=EXPIRY, forward=_spy_forward(), asof_ns=ASOF_NS)],
        underlying="SPY",
    )
    kw = {"data_root": tmp_path, "roots": ("SPY",), "crr_steps": 21}
    amer = greeks_asof(DT, ASOF_NS, r=R, **kw).to_pylist()[0]
    euro = greeks_asof(DT, ASOF_NS, r=R, european_iv=True, **kw).to_pylist()[0]

    assert amer["iv_engine"] == "american_crr"
    assert euro["iv_engine"] == "european_bsm"
    # Both are still priced on the tree, so only the sigma differs -- and the
    # European invert reads the early-exercise premium as extra volatility.
    assert amer["greeks_engine"] == euro["greeks_engine"] == "american_crr"
    assert euro["own_iv"] > amer["own_iv"]
    assert amer["own_iv"] == pytest.approx(SIGMA, rel=1e-4)


def test_empty_allowlisted_root_fails(tmp_path: Path) -> None:
    last = _spy_last()
    _write(
        tmp_path,
        snap=[_spy_snap(last)],
        fwd=[forward_row(underlying="SPY", expiry=EXPIRY, forward=_spy_forward(), asof_ns=ASOF_NS)],
        underlying="SPY",
    )
    with pytest.raises(ChainError, match="empty allowlisted root|root\\[SPXW\\]"):
        greeks_asof(DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPY", "SPXW"), crr_steps=21)


def test_mixed_underlyings_in_spy_only_query_fail(tmp_path: Path) -> None:
    last_spy = _spy_last()
    last_spxw = _spxw_last()
    write_records(
        partition_path(tmp_path, "option_snapshots", DT, f"snapshot_sweep-SPY-{ASOF_MS}.parquet"),
        "option_snapshots",
        [_spy_snap(last_spy)],
    )
    write_records(
        partition_path(tmp_path, "option_snapshots", DT, f"snapshot_sweep-SPX-{ASOF_MS}.parquet"),
        "option_snapshots",
        [_spxw_snap(last_spxw)],
    )
    write_records(
        partition_path(tmp_path, "forwards", DT, f"snapshot_sweep-SPY-{ASOF_MS}.parquet"),
        "forwards",
        [forward_row(underlying="SPY", expiry=EXPIRY, forward=_spy_forward(), asof_ns=ASOF_NS)],
    )
    write_records(
        partition_path(tmp_path, "forwards", DT, f"snapshot_sweep-SPX-{ASOF_MS}.parquet"),
        "forwards",
        [forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    with pytest.raises(ChainError, match="foreign|ticker_purity|SPXW"):
        greeks_asof(DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPY",), crr_steps=21)


def test_extra_schema_column_is_error(tmp_path: Path) -> None:
    last = _spxw_last()
    path = partition_path(tmp_path, "option_snapshots", DT, f"snapshot_sweep-SPX-{ASOF_MS}.parquet")
    write_records(path, "option_snapshots", [_spxw_snap(last)], extra={"bonus": [1.0]})
    write_records(
        partition_path(tmp_path, "forwards", DT, f"snapshot_sweep-SPX-{ASOF_MS}.parquet"),
        "forwards",
        [forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    with pytest.raises(SchemaError, match=r"option_snapshots: extra columns \['bonus'\], missing columns \[\]"):
        greeks_asof(DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPXW",))


def test_missing_forward_fails_loud(tmp_path: Path) -> None:
    last = _spxw_last()
    _write(
        tmp_path,
        snap=[_spxw_snap(last)],
        fwd=[forward_row(underlying="I:SPX", expiry="2026-12-18", forward=F_SPX, asof_ns=ASOF_NS)],
    )
    with pytest.raises(ChainError, match="no forward"):
        greeks_asof(DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPXW",))


def test_cli_happy_path(tmp_path: Path) -> None:
    last = _spxw_last()
    _write(
        tmp_path,
        snap=[_spxw_snap(last)],
        fwd=[forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    out = tmp_path / "greeks.parquet"
    rc = main(
        [
            "--date",
            DT.isoformat(),
            "--asof-ns",
            str(ASOF_NS),
            "--r",
            str(R),
            "--roots",
            "SPXW",
            "--data-root",
            str(tmp_path),
            "--output",
            str(out),
            "--crr-steps",
            "21",
        ]
    )
    assert rc == 0
    assert out.is_file()


def test_cli_output_oserror_exits_1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    last = _spxw_last()
    _write(
        tmp_path,
        snap=[_spxw_snap(last)],
        fwd=[forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    out = tmp_path / "greeks.parquet"

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("permission denied")

    monkeypatch.setattr("pricing.from_market.pq.write_table", boom)
    rc = main(
        [
            "--date",
            DT.isoformat(),
            "--asof-ns",
            str(ASOF_NS),
            "--r",
            str(R),
            "--roots",
            "SPXW",
            "--data-root",
            str(tmp_path),
            "--output",
            str(out),
            "--crr-steps",
            "21",
        ]
    )
    assert rc == 1
    assert not out.exists()


def test_q_column_uses_the_resolved_rate_in_curve_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """r=None resolves the curve per contract; q must come from THAT rate.

    ``resolve_q`` was handed the caller's ``r`` (None in curve mode) instead
    of the resolved per-contract rate, so every row carrying a forward landed
    with ``q = NaN`` -- in the drift canary's default configuration.
    """
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    # 5.00% at the 1M tenor: the 21-day T sits on the flat short end, so the
    # resolved rate equals the R the chain fixtures were built with.
    landing.write_clean(
        "treasury_yields",
        DT,
        [{"date": "2026-08-28", "yield_1_month": 5.00}],
        job="rates_sync",
        data_root=tmp_path,
    )
    last = _spy_last_american(n_steps=21)
    _write(
        tmp_path,
        snap=[_spy_snap(last)],
        fwd=[forward_row(underlying="SPY", expiry=EXPIRY, forward=_spy_forward(), asof_ns=ASOF_NS)],
        underlying="SPY",
    )
    row = greeks_asof(
        DT, ASOF_NS, r=None, data_root=tmp_path, roots=("SPY",), crr_steps=21
    ).to_pylist()[0]
    assert row["r"] == pytest.approx(0.05)
    assert math.isfinite(row["q"])
    assert row["q"] == pytest.approx(0.01, rel=1e-6)
    # Round-trips because the price was built on the same 21-step tree the
    # American inverter uses; sigma accuracy is bounded by the tree, not the
    # solver, so the tolerance is looser than the European rows above.
    assert row["own_iv"] == pytest.approx(SIGMA, rel=1e-4)


def test_curve_mode_reads_the_curve_under_data_root_not_the_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``greeks_asof(data_root=...)`` must price off THAT warehouse's curve.

    ``resolve_r`` used to call ``rate_for(asof, T)`` without the data root,
    so the curve always came from ``DATA_ROOT``. A staging run or a test
    pointed at another root then read the wrong curve, or none at all.
    """
    root = tmp_path / "warehouse"
    elsewhere = tmp_path / "env_root"
    elsewhere.mkdir()
    monkeypatch.setenv("DATA_ROOT", str(elsewhere))
    landing.write_clean(
        "treasury_yields",
        DT,
        [{"date": "2026-08-28", "yield_1_month": 5.00}],
        job="rates_sync",
        data_root=root,
    )
    last = _spy_last_american(n_steps=21)
    _write(
        root,
        snap=[_spy_snap(last)],
        fwd=[forward_row(underlying="SPY", expiry=EXPIRY, forward=_spy_forward(), asof_ns=ASOF_NS)],
        underlying="SPY",
    )
    row = greeks_asof(
        DT, ASOF_NS, r=None, data_root=root, roots=("SPY",), crr_steps=21
    ).to_pylist()[0]
    assert row["r"] == pytest.approx(0.05)


def test_single_quote_helpers_take_data_root_for_the_curve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from marketdata.types import Quote
    from pricing.engine import EuropeanBSM
    from pricing.from_market import (
        greeks_quote,
        implied_vol_quote,
        price_quote,
        resolve_r,
    )

    monkeypatch.setenv("DATA_ROOT", str(tmp_path / "env_root"))
    root = tmp_path / "warehouse"
    landing.write_clean(
        "treasury_yields",
        DT,
        [{"date": "2026-08-28", "yield_1_month": 5.00}],
        job="rates_sync",
        data_root=root,
    )
    contract = parse_opra(SPY)
    quote = Quote(
        contract=contract,
        last=_spy_last(q=0.0),
        day_close=None,
        underlying_price=S_SPY,
        asof_ns=ASOF_NS,
        open_interest=None,
    )
    T = year_fraction(contract, ASOF_NS)
    assert resolve_r(quote, None, T, data_root=root) == pytest.approx(0.05)
    euro = EuropeanBSM()
    px = price_quote(quote, sigma=SIGMA, q=0.0, engine=euro, data_root=root)
    assert px == pytest.approx(_spy_last(q=0.0), rel=1e-12)
    iv = implied_vol_quote(quote, q=0.0, data_root=root)
    assert iv == pytest.approx(SIGMA, rel=1e-8)
    cat = greeks_quote(quote, sigma=SIGMA, q=0.0, engine=euro, data_root=root)
    assert cat.price == pytest.approx(px, rel=1e-12)


def test_max_rows_does_not_starve_spy_after_spx_file(tmp_path: Path) -> None:
    """read_asof concatenates SPX before SPY; max_rows must not drop SPY."""
    last_spy = _spy_last()
    last_spxw = _spxw_last()
    write_records(
        partition_path(tmp_path, "option_snapshots", DT, f"snapshot_sweep-SPY-{ASOF_MS}.parquet"),
        "option_snapshots",
        [_spy_snap(last_spy)],
    )
    write_records(
        partition_path(tmp_path, "option_snapshots", DT, f"snapshot_sweep-SPX-{ASOF_MS}.parquet"),
        "option_snapshots",
        [_spxw_snap(last_spxw)],
    )
    write_records(
        partition_path(tmp_path, "forwards", DT, f"snapshot_sweep-SPY-{ASOF_MS}.parquet"),
        "forwards",
        [forward_row(underlying="SPY", expiry=EXPIRY, forward=_spy_forward(), asof_ns=ASOF_NS)],
    )
    write_records(
        partition_path(tmp_path, "forwards", DT, f"snapshot_sweep-SPX-{ASOF_MS}.parquet"),
        "forwards",
        [forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    table = greeks_asof(
        DT,
        ASOF_NS,
        r=R,
        data_root=tmp_path,
        roots=("SPY", "SPXW"),
        crr_steps=21,
        max_rows=1,
    )
    priced_roots = {row["root"] for row in table.to_pylist()}
    assert priced_roots == {"SPY", "SPXW"}


def test_max_rows_caps_crr_then_falls_back_to_european(tmp_path: Path) -> None:
    last = _spy_last()
    T = year_fraction(parse_opra(SPY), ASOF_NS)
    last_put = float(bsm_price(S_SPY, 500.0, T, R, SIGMA, "put", q=0.01))
    call = _spy_snap(last)
    put = snapshot_row(
        "O:SPY260918P00500000",
        strike=500.0,
        expiry=EXPIRY,
        underlying="SPY",
        cp="put",
        vendor_iv=0.25,
        vendor_delta=-0.45,
    )
    put["underlying_price"] = S_SPY
    put["last_trade_price"] = last_put
    put["day_close"] = last_put
    _write(
        tmp_path,
        snap=[call, put],
        fwd=[forward_row(underlying="SPY", expiry=EXPIRY, forward=_spy_forward(), asof_ns=ASOF_NS)],
        underlying="SPY",
    )
    table = greeks_asof(
        DT,
        ASOF_NS,
        r=R,
        data_root=tmp_path,
        roots=("SPY",),
        crr_steps=21,
        max_rows=1,
    )
    engines = [row["greeks_engine"] for row in table.to_pylist()]
    assert engines.count("american_crr") == 1
    assert engines.count("european_bsm") == 1


# ---------------------------------------------------------------------------
# Stale last prints (issue #44): age-filter on the trade's own stamp
# ---------------------------------------------------------------------------

HOUR_NS = 3_600_000_000_000


def _stale_spxw_snap(last: float, *, age_ns: int) -> dict:
    rec = _spxw_snap(last)
    rec["ticker"] = "O:SPXW260918C07705000"
    rec["details_strike_price"] = 7705.0
    rec["last_trade_sip_timestamp_ns"] = ASOF_NS - age_ns
    return rec


def test_stale_last_trade_is_skipped_and_counted(tmp_path: Path) -> None:
    last = _spxw_last()
    fresh = _spxw_snap(last)
    fresh["last_trade_sip_timestamp_ns"] = ASOF_NS - 60_000_000_000  # 1 min old
    stale = _stale_spxw_snap(last, age_ns=3 * HOUR_NS)
    _write(
        tmp_path,
        snap=[fresh, stale],
        fwd=[forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    counts = ChainCounts()
    # uninvertible="raise" is the default: staleness is a skip, not an error.
    table = greeks_asof(
        DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPXW",), crr_steps=21,
        counts=counts,
    )
    assert table.num_rows == 1
    assert counts.n_stale == 1
    assert counts.n_priced == 1
    assert counts.n_uninvertible == 0


def test_fresh_trade_with_stamp_prices_unchanged(tmp_path: Path) -> None:
    last = _spxw_last()
    rec = _spxw_snap(last)
    rec["last_trade_sip_timestamp_ns"] = ASOF_NS - 5 * 60_000_000_000
    _write(
        tmp_path,
        snap=[rec],
        fwd=[forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    counts = ChainCounts()
    row = greeks_asof(
        DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPXW",), crr_steps=21,
        counts=counts,
    ).to_pylist()[0]
    assert row["own_iv"] == pytest.approx(SIGMA, rel=1e-6)
    assert row["price_source"] == "last"
    assert counts.n_stale == 0


def test_day_close_priced_rows_are_not_age_filtered(tmp_path: Path) -> None:
    """Only rows whose market_price comes from ``last`` are age-filtered."""
    last = _spxw_last()
    rec = _spxw_snap(last)
    rec["last_trade_price"] = None
    rec["last_trade_sip_timestamp_ns"] = ASOF_NS - 5 * 24 * HOUR_NS
    _write(
        tmp_path,
        snap=[rec],
        fwd=[forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    counts = ChainCounts()
    row = greeks_asof(
        DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPXW",), crr_steps=21,
        counts=counts,
    ).to_pylist()[0]
    assert row["price_source"] == "close"
    assert counts.n_stale == 0
    assert counts.n_priced == 1


def test_max_trade_age_none_disables_the_filter(tmp_path: Path) -> None:
    last = _spxw_last()
    stale = _stale_spxw_snap(last, age_ns=30 * 24 * HOUR_NS)
    _write(
        tmp_path,
        snap=[stale],
        fwd=[forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    counts = ChainCounts()
    table = greeks_asof(
        DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPXW",), crr_steps=21,
        max_trade_age_ns=None, counts=counts,
    )
    assert table.num_rows == 1
    assert counts.n_stale == 0


def test_non_positive_max_trade_age_is_a_config_error(tmp_path: Path) -> None:
    last = _spxw_last()
    _write(
        tmp_path,
        snap=[_spxw_snap(last)],
        fwd=[forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    with pytest.raises(ChainError, match="max_trade_age_ns"):
        greeks_asof(
            DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPXW",),
            max_trade_age_ns=0,
        )


def test_below_intrinsic_rejects_are_counted_inside_uninvertible(tmp_path: Path) -> None:
    """The stale-print tail the age filter misses is still visible on its own."""
    good = _spy_snap(_spy_last_american(n_steps=21))
    good["last_trade_sip_timestamp_ns"] = ASOF_NS
    put = snapshot_row(
        "O:SPY260918P00540000",
        strike=540.0,
        expiry=EXPIRY,
        underlying="SPY",
        cp="put",
        vendor_iv=0.25,
        vendor_delta=-0.6,
    )
    put["underlying_price"] = S_SPY
    put["last_trade_price"] = 39.0  # below the American floor K - S = 40
    put["day_close"] = 39.0
    put["last_trade_sip_timestamp_ns"] = ASOF_NS
    _write(
        tmp_path,
        snap=[good, put],
        fwd=[forward_row(underlying="SPY", expiry=EXPIRY, forward=_spy_forward(), asof_ns=ASOF_NS)],
        underlying="SPY",
    )
    counts = ChainCounts()
    table = greeks_asof(
        DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPY",), crr_steps=21,
        uninvertible="skip", counts=counts,
    )
    assert table.num_rows == 1
    assert counts.n_uninvertible == 1
    assert counts.n_below_intrinsic == 1
    assert counts.n_stale == 0


# ---------------------------------------------------------------------------
# CLI with no --asof-ns: one as-of instant for the whole chain (B13)
# ---------------------------------------------------------------------------


def _cli_no_asof(tmp_path: Path, out: Path) -> int:
    return main(
        [
            "--date", DT.isoformat(),
            "--r", str(R),
            "--roots", "SPXW",
            "--data-root", str(tmp_path),
            "--output", str(out),
        ]
    )


def test_cli_without_asof_prices_at_the_latest_file_stamp(tmp_path: Path) -> None:
    """With no --asof-ns, T and trade age are measured from one instant.

    The quote's own stamp falls back to the trade time when there is no
    underlying stamp (SPX has none on this tier), so pricing each row at its
    own asof measured T from the trade and made every trade 0 minutes old.
    The CLI now uses the newest snapshot/forwards file stamp it reads.
    """
    traded_ns = ASOF_NS - 30 * 60_000_000_000  # 30 min before the sweep
    rec = _spxw_snap(_spxw_last(asof_ns=ASOF_NS))
    rec["underlying_last_updated_ns"] = None
    rec["last_trade_sip_timestamp_ns"] = traded_ns
    _write(
        tmp_path,
        snap=[rec],
        fwd=[forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    out = tmp_path / "greeks.parquet"
    assert _cli_no_asof(tmp_path, out) == 0
    row = pq.read_table(out).to_pylist()[0]
    assert row["asof_ns"] == ASOF_NS
    assert row["T"] == pytest.approx(year_fraction(parse_opra(SPXW), ASOF_NS), rel=1e-12)
    assert row["own_iv"] == pytest.approx(SIGMA, rel=1e-6)


def test_cli_without_asof_ages_trades_against_the_file_stamp(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A trade 3 h older than the sweep is stale, even with no --asof-ns."""
    rec = _spxw_snap(_spxw_last())
    rec["underlying_last_updated_ns"] = None
    rec["last_trade_sip_timestamp_ns"] = ASOF_NS - 3 * HOUR_NS
    _write(
        tmp_path,
        snap=[rec],
        fwd=[forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    assert _cli_no_asof(tmp_path, tmp_path / "greeks.parquet") == 1
    assert "stale=1" in capsys.readouterr().err


def test_cli_default_asof_covers_a_forwards_file_written_after_the_snapshot(
    tmp_path: Path,
) -> None:
    """The sweep writes forwards a few ms after the snapshot file. The
    default as-of is the newest stamp across both, so the newest forwards
    file is still read, exactly as before."""
    rec = _spxw_snap(_spxw_last())
    rec["underlying_last_updated_ns"] = None
    rec["last_trade_sip_timestamp_ns"] = ASOF_NS - 60_000_000_000
    write_records(
        partition_path(tmp_path, "option_snapshots", DT, f"snapshot_sweep-SPX-{ASOF_MS}.parquet"),
        "option_snapshots",
        [rec],
    )
    write_records(
        partition_path(tmp_path, "forwards", DT, f"snapshot_sweep-SPX-{ASOF_MS + 7}.parquet"),
        "forwards",
        [forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    out = tmp_path / "greeks.parquet"
    assert _cli_no_asof(tmp_path, out) == 0
    row = pq.read_table(out).to_pylist()[0]
    assert row["asof_ns"] == (ASOF_MS + 7) * 1_000_000


def test_cli_default_asof_ignores_files_of_roots_not_asked_for(tmp_path: Path) -> None:
    """``--roots SPXW`` takes its as-of from SPX files only. A SPY sweep
    that landed 20 minutes later must not age the SPX trades (the stale
    filter would then drop the only row and exit 1). The real sweep labels
    the index file ``I:SPX``, so that spelling must match SPXW too."""
    rec = _spxw_snap(_spxw_last())
    rec["underlying_last_updated_ns"] = None
    rec["last_trade_sip_timestamp_ns"] = ASOF_NS - 60_000_000_000
    write_records(
        partition_path(tmp_path, "option_snapshots", DT, f"snapshot_sweep-I:SPX-{ASOF_MS}.parquet"),
        "option_snapshots",
        [rec],
    )
    later_ms = ASOF_MS + 20 * 60 * 1000
    spy = dict(rec)
    spy["ticker"] = "O:SPY260918C00500000"
    spy["underlying_ticker"] = "SPY"
    write_records(
        partition_path(tmp_path, "option_snapshots", DT, f"snapshot_sweep-SPY-{later_ms}.parquet"),
        "option_snapshots",
        [spy],
    )
    write_records(
        partition_path(tmp_path, "forwards", DT, f"snapshot_sweep-I:SPX-{ASOF_MS}.parquet"),
        "forwards",
        [forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX, asof_ns=ASOF_NS)],
    )
    assert latest_stamp_ns(DT, tmp_path) == later_ms * 1_000_000
    assert latest_stamp_ns(DT, tmp_path, ("SPXW",)) == ASOF_NS
    assert latest_stamp_ns(DT, tmp_path, ("SPY",)) == later_ms * 1_000_000
    with pytest.raises(CatalogError, match=r"^no stamped snapshot or forwards file for 2026-.* \(roots VIX\)$"):
        latest_stamp_ns(DT, tmp_path, ("VIX",))

    out = tmp_path / "greeks.parquet"
    assert _cli_no_asof(tmp_path, out) == 0
    rows = pq.read_table(out).to_pylist()
    assert [row["asof_ns"] for row in rows] == [ASOF_NS]


# ---------------------------------------------------------------------------
# index_forwards guards
# ---------------------------------------------------------------------------


def _forwards_table(*rows: dict) -> pa.Table:
    schema = SCHEMAS["forwards"]
    return pa.Table.from_pylist(
        [{f.name: r.get(f.name) for f in schema} for r in rows], schema=schema
    )


def test_index_forwards_keys_on_canonical_underlying_and_expiry() -> None:
    out = index_forwards(_forwards_table(
        forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX),
        forward_row(underlying="SPY", expiry=EXPIRY, forward=S_SPY),
    ))
    assert set(out) == {("SPX", date(2026, 9, 18)), ("SPY", date(2026, 9, 18))}
    assert out[("SPX", date(2026, 9, 18))].forward == F_SPX


def test_index_forwards_rejects_a_row_with_no_underlying() -> None:
    with pytest.raises(ChainError, match="^forwards row missing underlying_ticker$"):
        index_forwards(_forwards_table(forward_row(underlying="", expiry=EXPIRY)))


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf")])
def test_index_forwards_rejects_a_non_positive_or_non_finite_forward(bad: float) -> None:
    with pytest.raises(ChainError, match=r"^invalid forward .* for SPX 2026-09-18$"):
        index_forwards(_forwards_table(
            forward_row(underlying="I:SPX", expiry=EXPIRY, forward=bad)
        ))


def test_index_forwards_rejects_duplicates_across_spellings() -> None:
    """I:SPX and SPX are one underlier, so two rows for one expiry clash."""
    with pytest.raises(ChainError, match="^duplicate forward for SPX 2026-09-18$"):
        index_forwards(_forwards_table(
            forward_row(underlying="I:SPX", expiry=EXPIRY, forward=F_SPX),
            forward_row(underlying="SPX", expiry=EXPIRY, forward=F_SPX + 1.0),
        ))


def test_index_forwards_rejects_an_empty_table() -> None:
    with pytest.raises(ChainError, match="^no valid forwards rows$"):
        index_forwards(_forwards_table())


# ---------------------------------------------------------------------------
# American price at intrinsic: the inverter returns 0.0, the chain refuses it
# ---------------------------------------------------------------------------

SPY_DEEP_PUT = "O:SPY260918P00650000"


def _deep_itm_spy_put_at_intrinsic() -> dict:
    """SPY 650 put with spot 500: exercised now on the tree, so its price is
    K - S at every sigma and no vol reproduces it."""
    rec = snapshot_row(
        SPY_DEEP_PUT, strike=650.0, expiry=EXPIRY, underlying="SPY", cp="put"
    )
    rec["underlying_price"] = S_SPY
    rec["last_trade_price"] = 650.0 - S_SPY
    rec["day_close"] = 650.0 - S_SPY
    return rec


def test_american_put_at_intrinsic_raises_with_the_zero_iv_message(tmp_path: Path) -> None:
    _write(
        tmp_path,
        snap=[_deep_itm_spy_put_at_intrinsic()],
        fwd=[forward_row(underlying="SPY", expiry=EXPIRY, forward=_spy_forward(), asof_ns=ASOF_NS)],
        underlying="SPY",
    )
    with pytest.raises(ValueError) as exc:
        greeks_asof(DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPY",), crr_steps=21)
    assert str(exc.value) == (
        f"{SPY_DEEP_PUT}: inverted IV is 0.0; engines require sigma > 0 "
        "(price at the intrinsic bound)"
    )


def test_american_put_at_intrinsic_is_skipped_as_uninvertible_not_below(tmp_path: Path) -> None:
    last = _spy_last_american(n_steps=21)
    _write(
        tmp_path,
        snap=[_spy_snap(last), _deep_itm_spy_put_at_intrinsic()],
        fwd=[forward_row(underlying="SPY", expiry=EXPIRY, forward=_spy_forward(), asof_ns=ASOF_NS)],
        underlying="SPY",
    )
    counts = ChainCounts()
    table = greeks_asof(
        DT, ASOF_NS, r=R, data_root=tmp_path, roots=("SPY",), crr_steps=21,
        uninvertible="skip", counts=counts,
    )
    assert [row["ticker"] for row in table.to_pylist()] == [SPY]
    assert counts.n_uninvertible == 1
    assert counts.n_below_intrinsic == 0
