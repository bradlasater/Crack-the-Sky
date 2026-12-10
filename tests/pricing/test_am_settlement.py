"""AM-settled expiries: the expiry-day session adds no variance.

SPX standard monthlies, VIX and VIXW settle on a value fixed at the 09:30
open of expiry day. Whatever trades after that open cannot move the payoff,
so on the day-bar path vol time must stop at the close of the session
before expiry. SPY and SPXW settle at the close and still count the expiry
session. Counting it for an AM root made T one session too long: about 10%
low IV four sessions out, 1.7% at 22.

Dates come from the box's own calendar (tests/pricing/conftest.py).
"""

from __future__ import annotations

import math
from datetime import date

import pytest

from pricing import surface as sf
from pricing import term_structure as ts
from pricing.bsm import price
from pricing.calendar import SessionCalendar
from pricing.daycount import (
    ACT_365,
    HybridSessions,
    TradingSessions,
    is_am_settled,
)

R = 0.04
VOL = 0.18
F = 7700.0

# Mon 2026-08-17 to the August SPX monthly, Fri 2026-08-21: four sessions.
MON = date(2026, 8, 17)
SPX_MONTHLY = date(2026, 8, 21)
# Thu 2026-08-13 to the August VIX expiry, Wed 2026-08-19: four sessions
# (Fri 14, Mon 17, Tue 18, Wed 19).
THU = date(2026, 8, 13)
VIX_EXPIRY = date(2026, 8, 19)


def _hybrid(cal: SessionCalendar) -> HybridSessions:
    return HybridSessions(TradingSessions(cal))


def _sym(root: str, expiry: date, kind: str, strike: float) -> str:
    return (f"O:{root}{expiry:%y%m%d}{'C' if kind == 'call' else 'P'}"
            f"{int(round(strike * 1000)):08d}")


def _chain(root: str, expiry: date, t: float, *, fwd: float = F,
           strikes: tuple[float, ...] | None = None, skew: float = 0.0) -> list[dict]:
    """Day bars priced in the forward measure at vol time ``t``."""
    if strikes is None:
        strikes = tuple(fwd * x for x in (0.98, 0.99, 1.0, 1.01, 1.02))
    bars = []
    for k in strikes:
        vol = VOL - skew * math.log(k / fwd)
        for kind in ("call", "put"):
            bars.append({"ticker": _sym(root, expiry, kind, k),
                         "close": float(price(fwd, k, t, R, vol, kind, q=R)),
                         "window_end_ns": 1})
    return bars


def _by_root(rows: list[dict]) -> dict[str, dict]:
    return {r["underlying"]: r for r in rows}


# ---------------------------------------------------------------------------
# Which roots settle at the open
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("root", "am"), [
    ("SPX", True), ("VIX", True), ("VIXW", True), ("SPY", False), ("SPXW", False),
])
def test_settlement_side_comes_from_the_opra_table(root: str, am: bool) -> None:
    assert is_am_settled(root) is am


# ---------------------------------------------------------------------------
# The conventions
# ---------------------------------------------------------------------------

def test_sessions_stop_before_an_am_expiry(session_calendar: SessionCalendar) -> None:
    bus = TradingSessions(session_calendar)
    assert bus.year_fraction(MON, SPX_MONTHLY) == 4 / 252.0
    assert bus.year_fraction(MON, SPX_MONTHLY, am_settled=True) == 3 / 252.0
    assert bus.year_fraction(THU, VIX_EXPIRY, am_settled=True) == 3 / 252.0


def test_act_365_stops_at_the_0930_settlement() -> None:
    """Calendar time runs to the settlement instant: 6.5 hours before the
    16:00 close that a date-pair count ends on, as on the live path."""
    assert ACT_365.year_fraction(MON, SPX_MONTHLY) == 4 / 365.0
    assert ACT_365.year_fraction(MON, SPX_MONTHLY, am_settled=True) == pytest.approx(
        (4 - 6.5 / 24.0) / 365.0, rel=1e-15)


def test_hybrid_applies_the_rule_on_both_sides(session_calendar: SessionCalendar) -> None:
    h = _hybrid(session_calendar)
    assert h.year_fraction(MON, SPX_MONTHLY, am_settled=True) == 3 / 252.0
    assert h.name_for(MON, SPX_MONTHLY, am_settled=True) == "bus/252"
    leaps = date(2031, 12, 19)
    assert h.year_fraction(MON, leaps, am_settled=True) == pytest.approx(
        ((leaps - MON).days - 6.5 / 24.0) / 365.0, rel=1e-15)
    assert h.name_for(MON, leaps, am_settled=True) == "act/365"


def test_pm_results_do_not_move(session_calendar: SessionCalendar) -> None:
    h = _hybrid(session_calendar)
    for start, end in ((MON, SPX_MONTHLY), (THU, VIX_EXPIRY), (MON, date(2031, 12, 19))):
        assert h.year_fraction(start, end, am_settled=False) == h.year_fraction(start, end)
        assert h.name_for(start, end, am_settled=False) == h.name_for(start, end)


# ---------------------------------------------------------------------------
# term_structure rows
# ---------------------------------------------------------------------------

def test_an_am_root_gets_one_session_less_than_a_pm_root(
    session_calendar: SessionCalendar,
) -> None:
    bars = (_chain("SPX", SPX_MONTHLY, 0.02) + _chain("SPXW", SPX_MONTHLY, 0.02)
            + _chain("SPY", SPX_MONTHLY, 0.02, fwd=770.0))
    rows = _by_root(ts.build_rows(bars, MON, roots=("SPX", "SPXW", "SPY"),
                                  rate_fn=lambda _a, _t: R,
                                  daycount=_hybrid(session_calendar)))
    assert rows["SPX"]["t_years"] == 3 / 252.0
    assert rows["SPXW"]["t_years"] == 4 / 252.0
    assert rows["SPY"]["t_years"] == 4 / 252.0
    assert {r["daycount"] for r in rows.values()} == {"bus/252"}


def test_a_vix_expiry_four_sessions_out_counts_three(
    session_calendar: SessionCalendar,
) -> None:
    bars = (_chain("VIX", VIX_EXPIRY, 0.02, fwd=18.0)
            + _chain("VIXW", VIX_EXPIRY, 0.02, fwd=18.0))
    rows = _by_root(ts.build_rows(bars, THU, roots=("VIX", "VIXW"),
                                  rate_fn=lambda _a, _t: R,
                                  daycount=_hybrid(session_calendar)))
    assert rows["VIX"]["t_years"] == 3 / 252.0
    assert rows["VIXW"]["t_years"] == 3 / 252.0


def test_the_am_row_inverts_with_the_shorter_t(session_calendar: SessionCalendar) -> None:
    """Price both roots at their true vol time and the true vol comes back.
    With the expiry session counted, SPX would read VOL * sqrt(3/4)."""
    bars = (_chain("SPX", SPX_MONTHLY, 3 / 252.0)
            + _chain("SPXW", SPX_MONTHLY, 4 / 252.0))
    rows = _by_root(ts.build_rows(bars, MON, roots=("SPX", "SPXW"),
                                  rate_fn=lambda _a, _t: R,
                                  daycount=_hybrid(session_calendar)))
    assert rows["SPX"]["atm_iv"] == pytest.approx(VOL, abs=1e-6)
    assert rows["SPXW"]["atm_iv"] == pytest.approx(VOL, abs=1e-6)


def test_the_last_day_before_an_am_expiry_has_no_vol_time(
    session_calendar: SessionCalendar,
) -> None:
    """Thursday close to a Friday-open settlement holds no session. Zero vol
    time is skipped, the same rule as a closure-only span."""
    thu = date(2026, 8, 20)
    bars = _chain("SPX", SPX_MONTHLY, 0.004) + _chain("SPXW", SPX_MONTHLY, 0.004)
    rows = _by_root(ts.build_rows(bars, thu, roots=("SPX", "SPXW"),
                                  rate_fn=lambda _a, _t: R,
                                  daycount=_hybrid(session_calendar)))
    assert "SPX" not in rows
    assert rows["SPXW"]["t_years"] == 1 / 252.0


def test_same_day_expiry_is_still_skipped(session_calendar: SessionCalendar) -> None:
    bars = _chain("SPX", SPX_MONTHLY, 0.004)
    for daycount in (_hybrid(session_calendar), ACT_365):
        assert ts.build_rows(bars, SPX_MONTHLY, roots=("SPX",),
                             rate_fn=lambda _a, _t: R, daycount=daycount) == []


# ---------------------------------------------------------------------------
# vol_surface slices
# ---------------------------------------------------------------------------

def test_surface_slices_use_the_settlement_side(session_calendar: SessionCalendar) -> None:
    day, expiry = date(2026, 8, 28), date(2026, 9, 25)  # 19 sessions
    strikes = tuple(float(x) for x in range(7300, 8101, 25))
    bars = (_chain("SPX", expiry, 18 / 252.0, strikes=strikes, skew=0.1)
            + _chain("SPXW", expiry, 19 / 252.0, strikes=strikes, skew=0.1))
    surfaces = sf.build_surfaces(bars, day, roots=("SPX", "SPXW"),
                                 rate_fn=lambda _a, _t: R,
                                 daycount=_hybrid(session_calendar))
    spx, spxw = surfaces["SPX"].slices[0], surfaces["SPXW"].slices[0]
    assert spx.t_years == 18 / 252.0
    assert spxw.t_years == 19 / 252.0
    assert spx.daycount == spxw.daycount == "bus/252"
    # Each root priced at its own true T describes the same smile.
    assert surfaces["SPX"].vol(F, spx.t_years) == pytest.approx(
        surfaces["SPXW"].vol(F, spxw.t_years), rel=1e-4)
