"""spy_spot: bar close wins; parity proxy fills holes; resid only on overlap."""

from __future__ import annotations

import json
import math
from datetime import date

import pytest

from ingest.common import landing
from ingest.common.config import Settings
from ingest.schemas import SCHEMAS
from pricing.calendar import SessionCalendar
from signals import spot as spot_mod
from signals.spot import (
    ROLL_DEBIAS_FRAC,
    SRC_BARS,
    SRC_PARITY,
    assemble,
    build_for_date,
    calibrate,
    load_dividends,
    proxy_spot,
    pv_dividends,
    rewrite_calibration,
    shortest_spy_term,
    spy_close,
    write_row,
)

SESSION = date(2026, 9, 2)
EXPIRY = date(2026, 9, 3)
DTE = 1
T = DTE / 365.0
R = 0.04
CLOSE = 765.16
F = 765.51


def _term(**over: object) -> dict:
    row = {
        "underlying": "SPY",
        "expiration_date": EXPIRY.isoformat(),
        "dte": DTE,
        "t_years": T,
        "daycount": "act/365",
        "forward": F,
        "rate": R,
    }
    row.update(over)
    return row


def _div(ex: str, cash: float) -> dict:
    return {
        "ticker": "SPY",
        "cash_amount": cash,
        "ex_dividend_date": ex,
        "dividend_type": "CD",
    }


def test_schema_has_the_documented_columns() -> None:
    names = [f.name for f in SCHEMAS["spy_spot"]]
    assert names == [
        "date", "spot", "forward", "dte", "rate", "q", "src", "resid",
    ]


def test_spy_close_picks_spy_and_ignores_vix_proxies() -> None:
    rows = [
        {"ticker": "VIXY", "close": 12.0},
        {"ticker": "SPY", "close": CLOSE},
        {"ticker": "UVXY", "close": 8.0},
    ]
    assert spy_close(rows) == pytest.approx(CLOSE)
    assert spy_close([{"ticker": "VIXY", "close": 12.0}]) is None
    assert spy_close([{"ticker": "SPY", "close": 0.0}]) is None


def test_shortest_spy_term_is_positive_dte_spy_only() -> None:
    rows = [
        _term(underlying="SPXW", dte=1, forward=7700.0),
        _term(dte=7, forward=766.0),
        _term(dte=1, forward=F),
        _term(dte=0, forward=764.0),
        _term(underlying="SPY", dte=2, forward=None),
    ]
    got = shortest_spy_term(rows)
    assert got is not None
    assert got["dte"] == 1
    assert got["forward"] == pytest.approx(F)
    assert shortest_spy_term([_term(dte=0)]) is None


def test_shortest_spy_term_refuses_an_unstamped_row() -> None:
    from signals.spot import SpotError

    with pytest.raises(SpotError, match="no daycount stamp"):
        shortest_spy_term([_term(daycount=None)])
    with pytest.raises(SpotError, match="unknown daycount"):
        shortest_spy_term([_term(daycount="hybrid")])


def test_proxy_uses_money_time_not_the_vol_stamp() -> None:
    """After the hybrid flip ``t_years`` is vol time. Discounting must not follow it."""
    vol_t = 3 / 252.0
    spot_wrong_t, _ = proxy_spot(_term(t_years=vol_t), [], SESSION)
    spot_act, _ = proxy_spot(_term(), [], SESSION)
    assert spot_wrong_t == pytest.approx(spot_act)
    assert spot_act == pytest.approx(F * math.exp(-R * T))
    assert spot_act != pytest.approx(F * math.exp(-R * vol_t))


def test_proxy_without_a_dividend_is_discounted_forward() -> None:
    spot, q = proxy_spot(_term(), [], SESSION)
    expected = F * math.exp(-R * T)
    assert spot == pytest.approx(expected)
    assert q == pytest.approx(0.0, abs=1e-12)
    reconstructed = spot * math.exp((R - q) * T)
    assert reconstructed == pytest.approx(F)


def test_proxy_adds_pv_of_dividends_inside_the_window() -> None:
    inside = _div("2026-09-03", 1.50)
    outside = _div("2026-09-04", 9.99)  # after expiry
    before = _div("2026-09-02", 9.99)  # session close does not earn this
    spot0, _ = proxy_spot(_term(), [], SESSION)
    spot, q = proxy_spot(_term(), [inside, outside, before], SESSION)
    t_ex = 1 / 365.0
    expected = spot0 + 1.50 * math.exp(-R * t_ex)
    assert spot == pytest.approx(expected)
    assert q == pytest.approx(R - math.log(F / spot) / T)
    assert spot > spot0
    reconstructed = spot * math.exp((R - q) * T)
    assert reconstructed == pytest.approx(F, rel=1e-12)


def test_pv_dividends_skips_non_positive_cash() -> None:
    assert pv_dividends([_div("2026-09-03", 0.0)], SESSION, EXPIRY, R) == 0.0
    assert pv_dividends([_div("2026-09-03", -1.0)], SESSION, EXPIRY, R) == 0.0


def test_bars_win_and_resid_is_proxy_minus_actual() -> None:
    row = assemble(SESSION, close=CLOSE, term=_term(), dividends=[])
    assert row is not None
    assert row["src"] == SRC_BARS
    assert row["spot"] == pytest.approx(CLOSE)
    proxy, q = proxy_spot(_term(), [], SESSION)
    assert row["resid"] == pytest.approx(proxy - CLOSE)
    assert row["q"] == pytest.approx(q)
    assert row["forward"] == pytest.approx(F)
    assert row["dte"] == DTE
    assert row["date"] == "2026-09-02"


def test_parity_fill_when_no_bar() -> None:
    row = assemble(SESSION, close=None, term=_term(), dividends=[])
    assert row is not None
    assert row["src"] == SRC_PARITY
    proxy, _ = proxy_spot(_term(), [], SESSION)
    assert row["spot"] == pytest.approx(proxy)
    assert row["resid"] is None


def test_a_published_close_fills_the_session_with_no_usable_tape() -> None:
    """2024-08-05: no bar, no closing forward, and a gap costs 23 forecasts."""
    day = date(2024, 8, 5)
    row = assemble(day, close=None, term=None, dividends=[])
    assert row is not None
    assert (row["src"], row["spot"]) == ("published", 517.38)
    assert [row[c] for c in ("forward", "dte", "rate", "q", "resid")] == [None] * 5
    # Every other session with no source still gets no row.
    assert assemble(date(2024, 8, 6), close=None, term=None, dividends=[]) is None


def test_a_published_close_loses_to_a_bar_and_beats_the_proxy(monkeypatch) -> None:
    monkeypatch.setattr(spot_mod, "PUBLISHED_CLOSES", {SESSION: 700.0})
    bar = assemble(SESSION, close=CLOSE, term=_term(), dividends=[])
    assert bar is not None and (bar["src"], bar["spot"]) == (SRC_BARS, CLOSE)
    row = assemble(SESSION, close=None, term=_term(), dividends=[])
    assert row is not None and (row["src"], row["spot"]) == ("published", 700.0)
    # It must not count in the proxy's error report.
    assert row["resid"] is None
    assert calibrate([row])["n_overlap"] == 0


def test_bars_only_leaves_proxy_columns_null() -> None:
    row = assemble(SESSION, close=CLOSE, term=None, dividends=[])
    assert row is not None
    assert row["src"] == SRC_BARS
    assert row["spot"] == pytest.approx(CLOSE)
    assert row["resid"] is None
    assert row["forward"] is None
    assert row["dte"] is None
    assert row["rate"] is None
    assert row["q"] is None


def test_neither_source_is_none() -> None:
    assert assemble(SESSION, close=None, term=None, dividends=[]) is None


def test_calibrate_reports_overlap_and_roll_threshold() -> None:
    rows = []
    for i, (spot, proxy) in enumerate(
        [(100.0, 100.2), (101.0, 101.1), (103.0, 103.4), (102.0, 102.0)]
    ):
        rows.append({
            "date": f"2026-09-0{i + 1}",
            "spot": spot,
            "src": SRC_BARS,
            "resid": proxy - spot,
        })
    rows.append({
        "date": "2026-08-01", "spot": 90.0, "src": SRC_PARITY, "resid": None,
    })
    report = calibrate(rows)
    assert report["n_rows"] == 5
    assert report["n_bars"] == 4
    assert report["n_parity"] == 1
    assert report["n_overlap"] == 4
    # even n=4: (0.1 + 0.2) / 2, not ordered[n//2] == 0.2
    assert report["median_abs_error"] == pytest.approx(0.15)
    assert report["max_abs_error"] == pytest.approx(0.4)
    assert report["median_abs_daily_move"] == pytest.approx(1.0)  # 1, 2, 1
    assert report["error_vs_move"] == pytest.approx(report["median_abs_error"] / 1.0)
    assert report["roll_debias_required"] is (
        report["error_vs_move"] >= ROLL_DEBIAS_FRAC
    )
    assert report["autocorr_lag1"] is not None


def test_calibrate_ignores_moves_across_parity_gaps() -> None:
    """Two bars with a parity fill between them are not a one-day move."""
    rows = [
        {"date": "2026-09-01", "spot": 100.0, "src": SRC_BARS, "resid": 0.1},
        {"date": "2026-09-02", "spot": 90.0, "src": SRC_PARITY, "resid": None},
        {"date": "2026-09-03", "spot": 110.0, "src": SRC_BARS, "resid": 0.1},
    ]
    report = calibrate(rows)
    assert report["n_bars"] == 2
    assert report["median_abs_daily_move"] is None


# Tue 09-01 .. Thu 09-10, 2026. 09-03 and 09-09 are sessions with no
# spy_spot row; Mon 09-07 is Labor Day. The two moves across a missing
# session are 9 dollars each, the true daily moves 1 dollar.
_GAPPY = [("2026-09-01", 100.0), ("2026-09-02", 101.0), ("2026-09-04", 110.0),
          ("2026-09-08", 111.0), ("2026-09-10", 120.0)]


def _gappy_rows() -> list[dict]:
    return [{"date": d, "spot": s, "src": SRC_BARS, "resid": 0.5} for d, s in _GAPPY]


def _sept_calendar() -> SessionCalendar:
    attested = {date(2026, 9, day): True for day in (1, 2, 3, 4, 8, 9, 10)}
    attested[date(2026, 9, 7)] = False
    return SessionCalendar(sessions=attested, holidays=frozenset(),
                           early_closes=frozenset(), forward_from=date(2026, 9, 11),
                           forward_through=date(2026, 12, 31))


def test_calibrate_drops_moves_across_a_missing_session() -> None:
    """A move across a session with no row is a two-session move. Counting it
    as a daily move inflates the median move, which shrinks error_vs_move
    and pushes the Roll-debias decision toward "no"."""
    report = calibrate(_gappy_rows(), _sept_calendar())
    # 09-01 -> 09-02 and 09-04 -> 09-08 (across the holiday) only.
    assert report["median_abs_daily_move"] == pytest.approx(1.0)
    assert report["error_vs_move"] == pytest.approx(0.5)
    assert report["roll_debias_required"] is True


def test_calibrate_without_a_calendar_uses_weekday_adjacency() -> None:
    """No calendar (a fresh box): the next weekday stands in for the next
    session. The holiday then looks like a gap too, which only drops a real
    move; a two-session move is still never counted as one."""
    report = calibrate(_gappy_rows())
    assert report["median_abs_daily_move"] == pytest.approx(1.0)  # 09-01 -> 09-02


def test_calibrate_skips_a_bar_row_without_a_usable_date() -> None:
    """A row with no date says nothing about adjacency. It must not end the
    report, as it did not before the adjacency check existed."""
    rows = [{"date": None, "spot": 99.0, "src": SRC_BARS, "resid": 0.5},
            {"date": "garbage", "spot": 98.0, "src": SRC_BARS, "resid": 0.5},
            *_gappy_rows()]
    for calendar in (None, _sept_calendar()):
        report = calibrate(rows, calendar)
        assert report["median_abs_daily_move"] == pytest.approx(1.0)


def test_rewrite_calibration_reads_the_warehouse_calendar(tmp_path) -> None:
    """With the calendar on disk, the move across Labor Day is a daily move."""
    settings = Settings(massive_api_key="k", data_root=tmp_path)
    meta = tmp_path / "_meta"
    meta.mkdir()
    (meta / "trading_days.json").write_text(json.dumps(
        {d.isoformat(): v for d, v in _sept_calendar().sessions.items()}),
        encoding="utf-8")
    (meta / "holidays.json").write_text(json.dumps([
        {"date": "2026-11-26", "exchange": "NYSE", "name": "Thanksgiving",
         "status": "closed"}]), encoding="utf-8")
    (tmp_path / "raw" / "holidays" / "dt=2026-09-11").mkdir(parents=True)
    # Only the holiday-spanning pair: a daily move with the calendar, a gap
    # under the weekday stand-in.
    for d, s in _GAPPY[2:4]:
        write_row(settings, date.fromisoformat(d),
                  {"date": d, "spot": s, "src": SRC_BARS, "resid": 0.5})
    report = rewrite_calibration(settings)
    assert report["median_abs_daily_move"] == pytest.approx(1.0)


def test_calibrate_empty() -> None:
    report = calibrate([])
    assert report["n_overlap"] == 0
    assert report["median_abs_error"] is None
    assert report["roll_debias_required"] is False


def test_write_row_projects_the_schema(tmp_path) -> None:
    settings = Settings(massive_api_key="k", data_root=tmp_path)
    row = assemble(SESSION, close=CLOSE, term=_term(), dividends=[])
    assert row is not None
    path = write_row(settings, SESSION, row)
    assert path.is_file()
    from marketdata.catalog import read_partition

    got = read_partition("spy_spot", SESSION, tmp_path).to_pylist()[0]
    assert got["src"] == SRC_BARS
    assert got["spot"] == pytest.approx(CLOSE)
    assert set(got) == {f.name for f in SCHEMAS["spy_spot"]}


def test_write_row_replaces_prior_output(tmp_path) -> None:
    settings = Settings(massive_api_key="k", data_root=tmp_path)
    row = assemble(SESSION, close=CLOSE, term=_term(), dividends=[])
    assert row is not None
    write_row(settings, SESSION, row)
    row2 = dict(row)
    row2["spot"] = 1.0
    write_row(settings, SESSION, row2)
    from marketdata.catalog import read_partition

    got = read_partition("spy_spot", SESSION, tmp_path).to_pylist()
    assert len(got) == 1
    assert got[0]["spot"] == pytest.approx(1.0)


def test_build_for_date_reads_the_three_sources(tmp_path) -> None:
    settings = Settings(massive_api_key="k", data_root=tmp_path)
    landing.write_clean(
        "underlying_day_bars",
        SESSION,
        [{
            "ticker": "SPY", "start_ms": 1, "open": CLOSE, "high": CLOSE,
            "low": CLOSE, "close": CLOSE, "volume": 1.0, "vwap": CLOSE,
            "transactions": 1,
        }],
        job="grouped_daily",
        data_root=tmp_path,
    )
    landing.write_clean(
        "atm_term_structure",
        SESSION,
        [{
            "date": SESSION.isoformat(), "underlying": "SPY",
            "expiration_date": EXPIRY.isoformat(), "dte": DTE, "t_years": T,
            "daycount": "act/365",
            "forward": F, "atm_strike": F, "call_price": 1.0, "put_price": 1.0,
            "call_iv": 0.1, "put_iv": 0.1, "atm_iv": 0.1, "rate": R,
            "pairs": 3, "method": "parity", "src": "day_bars",
        }],
        job="term_structure",
        data_root=tmp_path,
    )
    landing.write_clean(
        "dividends",
        SESSION,
        [_div("2026-06-18", 1.65)],
        job="dividends_sync-SPY",
        data_root=tmp_path,
    )
    row = build_for_date(settings, SESSION)
    assert row is not None
    assert row["src"] == SRC_BARS
    assert row["spot"] == pytest.approx(CLOSE)
    assert row["resid"] is not None


def _write_term(tmp_path, session: date, expiry: date, forward: float, rate: float) -> None:
    dte = (expiry - session).days
    landing.write_clean(
        "atm_term_structure",
        session,
        [{
            "date": session.isoformat(), "underlying": "SPY",
            "expiration_date": expiry.isoformat(), "dte": dte,
            "t_years": dte / 365.0, "daycount": "act/365",
            "forward": forward, "atm_strike": forward,
            "call_price": 1.0, "put_price": 1.0, "call_iv": 0.1, "put_iv": 0.1,
            "atm_iv": 0.1, "rate": rate, "pairs": 3, "method": "parity",
            "src": "day_bars",
        }],
        job="term_structure",
        data_root=tmp_path,
    )


def test_build_for_date_falls_back_to_later_dividend_snapshot(tmp_path) -> None:
    """Archive dates before the first dividends_sync still see historical ex-dates."""
    settings = Settings(massive_api_key="k", data_root=tmp_path)
    session = date(2022, 8, 31)
    expiry = date(2022, 9, 16)
    _write_term(tmp_path, session, expiry, 400.0, R)
    landing.write_clean(
        "dividends",
        date(2026, 9, 4),
        [_div("2022-09-02", 1.50)],
        job="dividends_sync-SPY",
        data_root=tmp_path,
    )
    assert load_dividends(settings, on_or_before=session)  # fallback, not empty
    row = build_for_date(settings, session)
    assert row is not None
    term = {
        "underlying": "SPY",
        "expiration_date": expiry.isoformat(),
        "dte": (expiry - session).days,
        "t_years": (expiry - session).days / 365.0,
        "forward": 400.0,
        "rate": R,
    }
    without, _ = proxy_spot(term, [], session)
    assert row["src"] == SRC_PARITY
    assert row["spot"] > without


def test_build_for_date_prefers_asof_dividend_snapshot(tmp_path) -> None:
    """The scheduled job must not skip forward to a later sync when one exists as-of."""
    settings = Settings(massive_api_key="k", data_root=tmp_path)
    _write_term(tmp_path, SESSION, EXPIRY, F, R)
    landing.write_clean(
        "dividends",
        date(2026, 9, 1),
        [_div("2026-09-03", 1.50)],
        job="dividends_sync-SPY",
        data_root=tmp_path,
    )
    landing.write_clean(
        "dividends",
        date(2026, 9, 4),
        [_div("2026-09-03", 9.99)],
        job="dividends_sync-SPY",
        data_root=tmp_path,
    )
    row = build_for_date(settings, SESSION)
    assert row is not None
    expected, _ = proxy_spot(_term(), [_div("2026-09-03", 1.50)], SESSION)
    assert row["spot"] == pytest.approx(expected)


def test_load_dividends_without_asof_is_the_latest_snapshot(tmp_path) -> None:
    settings = Settings(massive_api_key="k", data_root=tmp_path)
    landing.write_clean(
        "dividends", date(2026, 9, 1), [_div("2026-06-18", 1.0)],
        job="dividends_sync-SPY", data_root=tmp_path,
    )
    landing.write_clean(
        "dividends", date(2026, 9, 4), [_div("2026-06-18", 2.0)],
        job="dividends_sync-SPY", data_root=tmp_path,
    )
    rows = load_dividends(settings)
    assert rows[0]["cash_amount"] == pytest.approx(2.0)


def test_rewrite_calibration_from_what_did_land(tmp_path) -> None:
    """A partial archive walk still gets a report matching on-disk rows."""
    settings = Settings(massive_api_key="k", data_root=tmp_path)
    row = assemble(SESSION, close=CLOSE, term=_term(), dividends=[])
    assert row is not None
    write_row(settings, SESSION, row)
    report = rewrite_calibration(settings)
    assert report["n_rows"] == 1
    assert report["n_overlap"] == 1
    meta = tmp_path / "_meta" / "spy_spot_calibration.json"
    assert meta.is_file()
