"""Discount rate from the landed Treasury curve, interpolated to maturity.

Lives in ``ingest.common`` rather than ``pricing`` so the ingest jobs can use
it without importing the pricing stack (which carries numpy/scipy). It is
re-exported from :mod:`pricing.rates` for the pricing API surface.

Every option in this repo was priced with a hardcoded ``r`` (0.04 by default,
or ``DRIFT_CHECK_R``). For a 5-45 DTE book the correct discount rate is the
short end of the par curve -- 3.84% (1M) to 3.90% (3M) as of 2026-08-28 -- and
a flat 4.00% pushes a small, systematic, one-directional error into every
inverted IV.

This reads what ``ingest.jobs.rates_sync`` lands and interpolates **linearly in
time to maturity** across the quoted tenors, holding the endpoints flat outside
them. Linear-in-T on par yields is deliberately unclever: it is transparent,
monotone between quotes, and cannot manufacture a curve shape the data does not
contain. Anything fancier (bootstrapping zeros, splining forwards) is a
modelling choice that belongs where the model lives, not in a rate lookup.

Rates are quoted in **percent** in the source and returned here as **decimals**
(3.84 -> 0.0384), because that is what every pricing entry point expects.

Falls back loudly: a missing partition or an unusable curve raises rather than
silently returning a default, since a wrong ``r`` is invisible in the output.
"""

from __future__ import annotations

import bisect
import os
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

# Quoted tenors, in years. Only those the vendor actually populates are used;
# the schema carries 6M/3Y/7Y/20Y as nullable for completeness.
TENORS: tuple[tuple[str, float], ...] = (
    ("yield_1_month", 1.0 / 12.0),
    ("yield_3_month", 0.25),
    ("yield_6_month", 0.5),
    ("yield_1_year", 1.0),
    ("yield_2_year", 2.0),
    ("yield_3_year", 3.0),
    ("yield_5_year", 5.0),
    ("yield_7_year", 7.0),
    ("yield_10_year", 10.0),
    ("yield_20_year", 20.0),
    ("yield_30_year", 30.0),
)

DATASET = "treasury_yields"

# ``rates_sync`` lands a curve two to five days after its date. A curve that
# took longer than this was loaded later as history, so its landing date says
# nothing about when it was published.
MAX_LIVE_LAG = timedelta(days=7)


class RateCurveError(RuntimeError):
    """No usable curve for the requested date."""


class RateCurve:
    """One day's par curve, interpolated in time to maturity."""

    __slots__ = ("date", "points")

    def __init__(self, curve_date: str, points: list[tuple[float, float]]) -> None:
        if not points:
            raise RateCurveError(f"curve for {curve_date} has no populated tenors")
        self.date = curve_date
        self.points = sorted(points)

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> RateCurve:
        """Build from one ``treasury_yields`` record (percent -> decimal)."""
        pts = [
            (years, float(row[field]) / 100.0)
            for field, years in TENORS
            if row.get(field) is not None
        ]
        return cls(str(row.get("date") or ""), pts)

    def at(self, T: float) -> float:
        """Continuous-ish rate for maturity ``T`` years, flat outside the quotes."""
        if T <= 0:
            raise RateCurveError(f"maturity must be positive, got {T}")
        xs = [x for x, _ in self.points]
        if xs[0] >= T:
            return self.points[0][1]
        if xs[-1] <= T:
            return self.points[-1][1]
        i = bisect.bisect_left(xs, T)
        x0, y0 = self.points[i - 1]
        x1, y1 = self.points[i]
        return y0 + (y1 - y0) * (T - x0) / (x1 - x0)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"RateCurve({self.date}, {len(self.points)} tenors)"


def _data_root(data_root: str | os.PathLike[str] | None = None) -> Path:
    if data_root is not None:
        return Path(data_root)
    return Path(os.environ.get("DATA_ROOT", "/data/massive"))


def load_curve(
    on_or_before: date | str,
    data_root: str | os.PathLike[str] | None = None,
    landed_by: date | None = None,
) -> RateCurve:
    """Most recent curve at or before ``on_or_before``.

    ``landed_by`` hides every curve that was not on disk by that date. Jobs
    that build history need it; they should call :func:`load_session_curve`.

    The par curve is published on business days, so a Monday option is priced
    off Friday's curve.

    Memoised, because the read underneath is not cheap and the callers ask for
    the same curve over and over. Every partition must be scanned (see below),
    and ``pricing.from_market.resolve_r`` calls this once per *quote* -- so
    pricing one chain re-read the whole ``treasury_yields`` history, back to
    1962, several hundred times. ``pricing.term_structure.build_for_date``
    already works around it by hoisting the curve out of its expiry loop, and
    its docstring records what that was worth: a full-history backfill went
    from ~63 minutes to a few. Caching here fixes the rest of the callers
    without each having to know. Under that, the parsed history is kept per
    data root (see ``_HISTORY``), so a new date does not re-read the files.

    The cache is per process and every consumer is a short-lived job, so a
    curve landed by ``rates_sync`` mid-run is picked up by the next one.
    Anything that writes a curve and then reads it back in the same process --
    a long-lived service, or a test -- must call :func:`clear_curve_cache`
    rather than assume freshness.
    """
    want = on_or_before.isoformat() if isinstance(on_or_before, date) else str(on_or_before)
    # lru_cache needs hashable, stable keys; a PathLike would otherwise make
    # equal roots miss each other.
    return _load_curve_cached(want, str(_data_root(data_root)), landed_by)


def load_session_curve(
    session: date,
    data_root: str | os.PathLike[str] | None = None,
) -> RateCurve:
    """The curve the daily job for ``session`` sees, whenever it is asked for.

    The daily jobs run at noon on the calendar day after the session (Tue-Sat).
    Treasury publishes late, so they price Monday to Thursday off the curve
    from one business day before the session, and Friday off the one from two
    days before. Without the cut-off, a rebuild finds the session's own curve,
    which nobody had at the time (docs/plans/surface-coverage.md, finding 5).
    """
    return load_curve(session, data_root, landed_by=session + timedelta(days=1))


def clear_curve_cache() -> None:
    """Drop the memoised curves. Call after landing a new ``treasury_yields``."""
    _load_curve_cached.cache_clear()
    _HISTORY.clear()


# Parsed treasury_yields history per data root: (file signature, sorted
# dates, the row kept for each date, the day each one was available). The per-date memo above only helps
# when the same date is asked for again; an archive rebuild asks for a new
# date every session, and each one re-read the whole history (~0.12 s a date
# on the 1962+ file set). The signature is every file's path, mtime and
# size, so a curve landed or rewritten mid-process is picked up the next
# time a new date is looked up, exactly as the full re-read did.
_HISTORY: dict[
    str,
    tuple[tuple[tuple[str, int, int], ...], list[str], list[dict[str, Any]], list[date]],
] = {}


def _available_on(dates: list[str], landed: dict[str, date]) -> list[date]:
    """The day each curve could first be read, in the order of ``dates``.

    For a curve that landed within ``MAX_LIVE_LAG`` this is the partition it
    landed in. Everything before September 2026 was loaded in one go, so for
    those it is the second curve date after their own. That is when the live
    curves land, and it skips the bond-market holidays, which a count of
    weekdays would not.
    """
    out = []
    for i, d in enumerate(dates):
        if landed[d] - date.fromisoformat(d) <= MAX_LIVE_LAG or i + 2 >= len(dates):
            out.append(landed[d])
        else:
            out.append(date.fromisoformat(dates[i + 2]))
    return out


def _history(data_root: str) -> tuple[list[str], list[dict[str, Any]], list[date]]:
    import pyarrow.parquet as pq

    root = Path(data_root) / "clean" / DATASET
    if not root.is_dir():
        raise RateCurveError(
            f"no {DATASET} data under {root}; run `python -m ingest.jobs.rates_sync`"
        )

    # Every partition must be scanned. `dt=` is the *ingestion run date*, not
    # the curve date: a resumed `--full` walk writes progressively older
    # history into progressively newer partitions, so the newest partition can
    # hold 1962 rows while an older one holds last week's curve. Stopping at
    # the first partition with any match would then return a decades-stale
    # curve for a current quote.
    files = [path for part in sorted(root.glob("dt=*")) for path in sorted(part.glob("*.parquet"))]
    signature = tuple(
        (str(path), st.st_mtime_ns, st.st_size) for path in files for st in (path.stat(),)
    )
    cached = _HISTORY.get(data_root)
    if cached is not None and cached[0] == signature:
        return cached[1:]

    # Tie rule: when two rows carry the same date, the first one in
    # partition, file and row order wins (the old scan replaced its best
    # row only on a strictly later date).
    by_date: dict[str, dict[str, Any]] = {}
    landed: dict[str, date] = {}
    for path in files:
        partition = date.fromisoformat(path.parent.name.removeprefix("dt="))
        for row in pq.read_table(path).to_pylist():
            d = str(row.get("date") or "")
            if d and d not in by_date:
                by_date[d] = row
                landed[d] = partition
    dates = sorted(by_date)
    rows = [by_date[d] for d in dates]
    available = _available_on(dates, landed)
    _HISTORY[data_root] = (signature, dates, rows, available)
    return dates, rows, available


@lru_cache(maxsize=64)
def _load_curve_cached(want: str, data_root: str, landed_by: date | None) -> RateCurve:
    dates, rows, available = _history(data_root)
    # Newest date at or before ``want``; plain string order, as before.
    i = bisect.bisect_right(dates, want)
    while landed_by is not None and i > 0 and available[i - 1] > landed_by:
        i -= 1
    if i == 0:
        raise RateCurveError(
            f"no {DATASET} row at or before {want}"
            + (f" that had landed by {landed_by}" if landed_by else "")
        )
    return RateCurve.from_row(rows[i - 1])


def rate_for(
    on_or_before: date | str,
    T: float,
    data_root: str | os.PathLike[str] | None = None,
) -> float:
    """Discount rate (decimal) for maturity ``T`` years as of a date."""
    return load_curve(on_or_before, data_root).at(T)
