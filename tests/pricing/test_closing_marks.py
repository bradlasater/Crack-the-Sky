"""Tests for the closing-hour prices the ATM curve and the surface are built from.

What must hold: a price comes from the last hour or not at all, a half day uses
its own close, and a tape that is not complete is refused instead of priced.
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from ingest.common import landing
from ingest.common.config import Settings
from ingest.common.market_gate import ET
from pricing import closing_marks as cm
from pricing import surface as sf
from pricing import term_structure as ts
from pricing.bsm import price
from pricing.daycount import ACT_365

DAY = date(2026, 8, 28)
R = 0.04


def _settings(root: Path) -> Settings:
    return Settings(massive_api_key="k", data_root=root, log_root=root / "logs")


def _bar(ticker: str, hhmm: str, close: float, d: date = DAY, src: str = "flatfile") -> dict:
    at = datetime.combine(d, datetime.strptime(hhmm, "%H:%M").time(), tzinfo=ET)
    return {"ticker": ticker, "window_start_ns": int(at.timestamp()) * 10**9,
            "close": close, "src": src}


def _land(root: Path, *bars: dict, d: date = DAY) -> None:
    landing.write_clean("option_minute_bars", d, list(bars), job="flatfile_pull", data_root=root)


def _marks(root: Path, d: date = DAY) -> dict[str, float]:
    return {m["ticker"]: m["close"] for m in cm.read_closing_marks(_settings(root), d)}


# ---------------------------------------------------------------------------
# Which price
# ---------------------------------------------------------------------------

def test_the_price_is_the_last_trade_inside_the_last_hour(tmp_path: Path) -> None:
    _land(tmp_path,
          _bar("A", "15:59", 3.0), _bar("A", "15:00", 1.0), _bar("A", "15:30", 2.0),
          _bar("B", "15:00", 7.0))
    assert _marks(tmp_path) == {"A": 3.0, "B": 7.0}


def test_trades_outside_the_window_give_no_price(tmp_path: Path) -> None:
    """Too early is the stale price this module exists to avoid. After 16:00 is
    a different moment from the rest of the chain. Neither is a fallback."""
    _land(tmp_path, _bar("SPY", "15:59", 1.0),
          _bar("EARLY", "14:59", 5.0), _bar("LATE", "16:00", 6.0),
          _bar("BOTH", "15:10", 8.0), _bar("BOTH", "16:10", 9.0))
    assert _marks(tmp_path) == {"SPY": 1.0, "BOTH": 8.0}


def test_two_copies_of_the_file_give_one_price_each(tmp_path: Path) -> None:
    """reconcile writes its file before it moves the old one away."""
    bars = [_bar("A", "15:58", 2.0), _bar("B", "15:59", 3.0)]
    _land(tmp_path, *bars)
    _land(tmp_path, *bars)
    assert len(cm.read_closing_marks(_settings(tmp_path), DAY)) == 2


def test_a_session_with_no_bars_is_empty(tmp_path: Path) -> None:
    assert cm.read_closing_marks(_settings(tmp_path), DAY) == []


# ---------------------------------------------------------------------------
# Half days
# ---------------------------------------------------------------------------

# Every half day on the tape from 2022-08-31 to 2026-12-22, found by looking for
# sessions that stop trading at 13:00-13:15, plus the next one on the calendar.
HALF_DAYS = [
    "2022-11-25", "2023-07-03", "2023-11-24", "2024-07-03", "2024-11-29", "2024-12-24",
    "2025-07-03", "2025-11-28", "2025-12-24", "2026-11-27", "2026-12-24",
]


def test_the_rule_gives_exactly_the_half_days_on_the_tape() -> None:
    """holidays.json keeps no past dates, so a rebuild depends on this rule."""
    d, found = date(2022, 8, 31), []
    while d <= date(2026, 12, 31):
        if cm._half_day_by_rule(d):
            found.append(d.isoformat())
        d += timedelta(days=1)
    assert found == HALF_DAYS


def test_a_half_day_uses_the_hour_before_one_pm(tmp_path: Path) -> None:
    d = date(2025, 11, 28)
    _land(tmp_path, _bar("A", "12:59", 2.0, d), _bar("B", "11:59", 5.0, d),
          _bar("C", "13:05", 6.0, d), d=d)
    assert _marks(tmp_path, d) == {"A": 2.0}


def test_the_vendor_calendar_can_add_a_half_day(tmp_path: Path) -> None:
    (tmp_path / "_meta").mkdir()
    (tmp_path / "_meta" / "holidays.json").write_text(
        json.dumps([{"date": DAY.isoformat(), "status": "early-close"}]))
    assert cm.session_close_et(DAY, tmp_path).hour == 13
    assert cm.session_close_et(DAY - timedelta(days=1), tmp_path).hour == 16


# ---------------------------------------------------------------------------
# Tapes that must be refused
# ---------------------------------------------------------------------------

def test_live_capture_alone_is_refused(tmp_path: Path) -> None:
    _land(tmp_path, _bar("A", "15:59", 3.0, src="ws"))
    with pytest.raises(cm.MarksError, match="no flat-file rows yet"):
        cm.read_closing_marks(_settings(tmp_path), DAY)


def test_live_capture_beside_the_flat_file_is_ignored(tmp_path: Path) -> None:
    _land(tmp_path, _bar("A", "15:58", 3.0))
    _land(tmp_path, _bar("A", "15:59", 99.0, src="ws"))
    assert _marks(tmp_path) == {"A": 3.0}


@pytest.mark.parametrize("last", ["13:15", "15:20"])
def test_a_tape_that_stops_early_is_refused(tmp_path: Path, last: str) -> None:
    """2024-08-05: the vendor's file ends at 13:15 on a full session."""
    _land(tmp_path, _bar("A", "10:00", 1.0), _bar("A", last, 3.0))
    with pytest.raises(cm.MarksError, match="stop more than 5 minutes before the 16:00"):
        cm.read_closing_marks(_settings(tmp_path), DAY)


def test_a_full_day_read_as_a_half_day_is_refused(tmp_path: Path) -> None:
    d = date(2025, 11, 28)
    _land(tmp_path, *(_bar("A", f"{h}:59", 1.0, d) for h in range(10, 16)), d=d)
    with pytest.raises(cm.MarksError, match="really a half day"):
        cm.read_closing_marks(_settings(tmp_path), d)


# ---------------------------------------------------------------------------
# Forwards
# ---------------------------------------------------------------------------

E1, E2, E3 = date(2026, 9, 4), date(2026, 9, 11), date(2026, 9, 25)
F1, F3 = 7700.0, 7723.0
# On the straight line in log price between E1 (7 days) and E3 (28 days).
F2 = math.exp(math.log(F1) + (math.log(F3) - math.log(F1)) * (14 - 7) / (28 - 7))


def _chain(root: str, expiry: date, F: float, *, paired: int, otm: bool = True) -> list[dict]:
    """Closing prices at 18% vol, with ``paired`` strikes that have both legs."""
    t = (expiry - DAY).days / 365.0
    strikes = [7500.0 + 25.0 * i for i in range(17)]
    both = sorted(strikes, key=lambda k: abs(k - F))[:paired]
    out = []
    for k in strikes:
        for kind in ("call", "put"):
            if k not in both and (not otm or (kind == "call") != (k >= F)):
                continue
            sym = f"O:{root}{expiry:%y%m%d}{kind[0].upper()}{int(k * 1000):08d}"
            out.append({"ticker": sym, "window_end_ns": 1,
                        "close": float(price(F, k, t, R, 0.18, kind, q=R))})
    return out


def _forwards(root: str, bars: list[dict]) -> dict[str, dict]:
    got = cm.closing_forwards(ts.bars_to_chain(bars, root), root, DAY, lambda _e: R)
    assert [f["expiration_date"] for f in got] == sorted(f["expiration_date"] for f in got)
    return {f["expiration_date"]: f for f in got}


@pytest.mark.parametrize("paired", [0, 1, 2])
def test_a_thin_expiry_takes_its_forward_from_its_neighbours(paired: int) -> None:
    bars = (_chain("SPXW", E1, F1, paired=5) + _chain("SPXW", E3, F3, paired=5)
            # Priced off a wrong forward, so its own parity would be visible.
            + _chain("SPXW", E2, F2 + 40.0, paired=paired))
    got = _forwards("SPXW", bars)[E2.isoformat()]
    assert got["forward"] == pytest.approx(F2, abs=1e-6)
    assert (got["method"], got["pairs"]) == ("interp", paired)


def test_an_expiry_with_enough_pairs_keeps_its_own_forward() -> None:
    bars = (_chain("SPXW", E1, F1, paired=5) + _chain("SPXW", E3, F3, paired=5)
            + _chain("SPXW", E2, F2 + 40.0, paired=cm.MIN_PAIRS))
    got = _forwards("SPXW", bars)[E2.isoformat()]
    assert got["forward"] == pytest.approx(F2 + 40.0, abs=1e-6)
    assert got["method"] == "parity"


def test_a_thin_expiry_at_the_end_is_never_extrapolated() -> None:
    bars = _chain("SPXW", E1, F1, paired=5) + _chain("SPXW", E2, F2, paired=5)
    own = _forwards("SPXW", bars + _chain("SPXW", E3, F3, paired=1))[E3.isoformat()]
    assert (own["method"], own["pairs"]) == ("parity", 1)
    assert own["forward"] == pytest.approx(F3, abs=1e-6)
    assert E3.isoformat() not in _forwards("SPXW", bars + _chain("SPXW", E3, F3, paired=0))


def test_vix_forwards_are_never_interpolated() -> None:
    """Each VIX forward is its own future; neighbours miss it by 1-2%."""
    bars = (_chain("VIX", E1, F1, paired=5) + _chain("VIX", E3, F3, paired=5))
    got = _forwards("VIX", bars + _chain("VIX", E2, F2 + 40.0, paired=1))[E2.isoformat()]
    assert got["method"] == "parity"
    assert E2.isoformat() not in _forwards("VIX", bars + _chain("VIX", E2, F2, paired=0))


def test_an_expiry_with_no_pair_gets_a_smile_but_no_atm_row() -> None:
    bars = (_chain("SPXW", E1, F1, paired=5) + _chain("SPXW", E3, F3, paired=5)
            + _chain("SPXW", E2, F2, paired=0))
    kw = {"roots": ("SPXW",), "rate_fn": lambda _a, _t: R, "daycount": ACT_365}
    slices = {s.expiration_date: s for s in sf.build_surfaces(bars, DAY, **kw)["SPXW"].slices}
    assert set(slices) == {E1.isoformat(), E2.isoformat(), E3.isoformat()}
    mid = slices[E2.isoformat()]
    assert mid.forward == pytest.approx(F2, abs=1e-6)
    # The prices were made at a flat 18%, so that is what the fit must return.
    assert math.sqrt(mid.total_variance(0.0) / mid.t_years) == pytest.approx(0.18, abs=2e-3)
    assert {r["expiration_date"] for r in ts.build_rows(bars, DAY, **kw)} \
        == {E1.isoformat(), E3.isoformat()}


def test_the_atm_row_uses_the_filled_in_forward() -> None:
    bars = (_chain("SPXW", E1, F1, paired=5) + _chain("SPXW", E3, F3, paired=5)
            + _chain("SPXW", E2, F2 + 40.0, paired=1))
    rows = {r["expiration_date"]: r for r in ts.build_rows(
        bars, DAY, roots=("SPXW",), rate_fn=lambda _a, _t: R, daycount=ACT_365)}
    mid = rows[E2.isoformat()]
    assert (mid["method"], mid["pairs"], mid["src"]) == ("interp", 1, "close_60m")
    assert mid["forward"] == pytest.approx(F2, abs=1e-6)
