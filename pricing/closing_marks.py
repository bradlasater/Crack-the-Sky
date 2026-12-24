"""Closing prices for the option chain, all taken from the same hour.

A day-bar close is a contract's last trade of the day, and that trade can be
hours old. On 40 sampled sessions the median strike in the 5-45 DTE book last
traded 36 minutes before the close, and one in ten was over five hours old.
SPXW also trades after 16:00, so some closes are newer than the others. A
smile fitted to such prices mixes several moments of the day.

This module builds the prices that ``pricing.term_structure`` and
``pricing.surface`` use instead, from ``option_minute_bars``:

* **The price** is the close of a contract's last minute bar in the final
  ``MARK_WINDOW`` before the close. A contract with no trade in that window
  has no price. There is no fallback to the day close, because that would
  bring the old prices back.
* **The forward** comes from put-call parity on those same prices. An expiry
  with fewer than ``MIN_PAIRS`` call/put pairs takes its forward from the
  expiries on both sides of it (:func:`closing_forwards`).

The choices and the numbers behind them are in
``docs/plans/surface-coverage.md``, decision 10.

**Which close.** 16:00 ET, or 13:00 on a half day. ``_meta/holidays.json``
lists only current and future dates, so past half days come from the NYSE rule
in :func:`_half_day_by_rule`. The tape is then checked against the answer, so
a wrong close raises instead of giving prices from the wrong hour.

**Only flat-file bars.** Before the flat file lands, a partition can hold bars
from the websocket capture, which may have gaps. Those are refused with
:class:`MarksError`, and the scheduled jobs try again 30 minutes later.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from ingest.common.config import Settings
from ingest.common.market_gate import EARLY_CLOSE, ET, REGULAR_CLOSE, load_early_closes
from ingest.jobs import forward_from_parity

DATASET = "option_minute_bars"
SRC = "close_60m"  # stamped on every row built from these prices

MARK_WINDOW = timedelta(minutes=60)

# The last bar of the session must start this close to the close. The whole
# archive passes except 2024-08-05, where the vendor's file stops at 13:15.
MAX_TAPE_GAP = timedelta(minutes=5)

# Options trade until 15 minutes after the close. On the ten half days in the
# archive under 1% of bars start later than that; on a full day read as a half
# day, a large part of the afternoon would.
LATE_BAR_AFTER = timedelta(minutes=16)
MAX_LATE_BARS = 0.10

# Parity picks the strike with the smallest |C - P|. With one or two pairs that
# strike can be far from the money, or one of its two prices can be off.
MIN_PAIRS = 3

# Roots whose forwards lie on one smooth curve, so a missing one can be read
# from its neighbours. Hiding known forwards and filling them back in, on 121
# sessions, gave a median error of 2-6 bp here. For VIX and VIXW it gave
# 75-180 bp: each of those forwards is its own VX future. They keep plain parity.
INTERPOLATED_ROOTS = ("SPY", "SPX", "SPXW")


class MarksError(RuntimeError):
    """The minute bars for a session are present but cannot give closing prices."""


def _half_day_by_rule(d: date) -> bool:
    """True on the NYSE's regular half days.

    The day after Thanksgiving, and July 3 and December 24 when they fall on
    Monday to Thursday. On a Friday the exchange is closed for the holiday
    itself. The rule gives exactly the ten half days seen on the tape from
    2022-08-31 to 2026-12-22.
    """
    if (d.month, d.day) in ((7, 3), (12, 24)):
        return d.weekday() <= 3
    return d.month == 11 and d.weekday() == 4 and 23 <= d.day <= 29


def session_close_et(d: date, data_root: Path | str | None = None) -> datetime:
    """The close of session ``d`` in ET, for past dates as well as future ones."""
    half = _half_day_by_rule(d) or d in load_early_closes(data_root)
    return datetime.combine(d, EARLY_CLOSE if half else REGULAR_CLOSE, tzinfo=ET)


def _ns(t: datetime) -> int:
    return int(t.timestamp()) * 1_000_000_000


def read_closing_marks(settings: Settings, d: date) -> list[dict[str, Any]]:
    """One row per contract that traded in the window: ticker, close, window_end_ns.

    Returns an empty list when the session has no minute bars at all. Raises
    :class:`MarksError` when there are bars but they are not the complete flat
    file: websocket rows only, a tape that stops early, or a tape that does not
    match the expected close.
    """
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    part = Path(settings.data_root) / "clean" / DATASET / f"dt={d.isoformat()}"
    paths = sorted(part.glob("*.parquet")) if part.is_dir() else []
    if not paths:
        return []
    # Two files can be here while reconcile swaps one for the other. They hold
    # the same bars, so taking one price per contract below is still right.
    bars = pa.concat_tables(
        pq.read_table(p, columns=["ticker", "window_start_ns", "close", "src"]) for p in paths
    )
    bars = bars.filter(pc.equal(bars["src"], "flatfile"))
    if bars.num_rows == 0:
        raise MarksError(f"{d}: {DATASET} has no flat-file rows yet, only the live capture")

    close = session_close_et(d, settings.data_root)
    start = bars["window_start_ns"]
    late = pc.sum(pc.greater_equal(start, _ns(close + LATE_BAR_AFTER))).as_py() or 0
    if late > MAX_LATE_BARS * bars.num_rows:
        raise MarksError(
            f"{d}: {late} of {bars.num_rows} bars start well after the expected "
            f"{close:%H:%M} close; is this really a half day?"
        )
    window = bars.filter(pc.and_(
        pc.greater_equal(start, _ns(close - MARK_WINDOW)), pc.less(start, _ns(close))
    )).sort_by("window_start_ns")
    last = window["window_start_ns"][-1].as_py() if window.num_rows else None
    if last is None or last < _ns(close - MAX_TAPE_GAP):
        raise MarksError(
            f"{d}: the minute bars stop more than {MAX_TAPE_GAP.seconds // 60} minutes "
            f"before the {close:%H:%M} close, so there are no closing prices"
        )

    marks: dict[str, dict[str, Any]] = {}
    for ticker, start_ns, px in zip(
        window["ticker"].to_pylist(), window["window_start_ns"].to_pylist(),
        window["close"].to_pylist(), strict=True,
    ):
        if px is not None:
            # In time order, so the last bar of each contract is the one kept.
            marks[ticker] = {"ticker": ticker, "close": px,
                             "window_end_ns": start_ns + 60 * 1_000_000_000}
    return list(marks.values())


def closing_forwards(
    chain: list[dict[str, Any]],
    root: str,
    d: date,
    rate_for_expiry: Callable[[date], float],
) -> list[dict[str, Any]]:
    """The parity forward per expiry, with thin expiries filled from neighbours.

    An expiry of an ``INTERPOLATED_ROOTS`` root with fewer than ``MIN_PAIRS``
    pairs gets the forward read off a straight line in log price against
    calendar days, between the nearest earlier and later expiries that have
    enough pairs. Its ``method`` is then ``interp`` and ``pairs`` keeps the true
    count, which can be 0. With no such neighbour on one side, it keeps its own
    parity forward if it has one, and is left out otherwise.
    """
    own = {f["expiration_date"]: f
           for f in forward_from_parity(chain, rate_for_expiry, asof_date=d)}
    if root in INTERPOLATED_ROOTS:
        def days(expiry: str) -> int:
            return (date.fromisoformat(str(expiry)[:10]) - d).days

        known = sorted((days(e), math.log(f["forward"])) for e, f in own.items()
                       if f["pairs"] >= MIN_PAIRS and f["forward"] > 0)
        for expiry in {rec["details_expiration_date"] for rec in chain}:
            if expiry in own and own[expiry]["pairs"] >= MIN_PAIRS:
                continue
            t = days(expiry)
            before = [p for p in known if p[0] < t]
            after = [p for p in known if p[0] > t]
            if not before or not after:
                continue
            (t0, y0), (t1, y1) = before[-1], after[0]
            own[expiry] = {
                "pairs": 0, **own.get(expiry, {}),
                "expiration_date": expiry,
                "forward": math.exp(y0 + (y1 - y0) * (t - t0) / (t1 - t0)),
                "method": "interp",
            }
    return [own[e] for e in sorted(own)]
