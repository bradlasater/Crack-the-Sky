"""Discount rate from the landed Treasury curve, interpolated to maturity.

Lives in ``ingest.common`` rather than ``pricing`` so the ingest jobs can use
it without importing the pricing stack (which carries numpy/scipy). It is
re-exported from :mod:`pricing.rates` for the pricing API surface.

Reads what ``ingest.jobs.rates_sync`` lands and interpolates **linearly in
time to maturity** across the quoted tenors, holding the endpoints flat outside
them.

Rates are quoted in **percent** in the source and returned here as **decimals**
(3.84 -> 0.0384), because that is what every pricing entry point expects.

There is no default rate: a missing partition or an unusable curve raises,
since a wrong ``r`` is invisible in the output.
See docs/decisions/treasury-curve-no-default-rate.md.
"""

from __future__ import annotations

import bisect
import os
from datetime import date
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
) -> RateCurve:
    """Most recent curve at or before ``on_or_before``.

    The par curve is published on business days, so a Monday option is priced
    off Friday's curve.

    Memoised per process, because callers ask for the same curve once per quote
    and every partition must be scanned (see ``_history``). Anything that
    writes a curve and then reads it back in the same process must call
    :func:`clear_curve_cache`.
    """
    want = on_or_before.isoformat() if isinstance(on_or_before, date) else str(on_or_before)
    # lru_cache needs hashable, stable keys; a PathLike would otherwise make
    # equal roots miss each other.
    return _load_curve_cached(want, str(_data_root(data_root)))


def clear_curve_cache() -> None:
    """Drop the memoised curves. Call after landing a new ``treasury_yields``."""
    _load_curve_cached.cache_clear()
    _HISTORY.clear()


# Parsed treasury_yields history per data root: (file signature, sorted dates,
# the row kept for each date), so an archive rebuild does not re-read it for
# every session. The signature is every file's path, mtime and size, so a curve
# landed mid-process is picked up the next time a new date is looked up.
_HISTORY: dict[str, tuple[tuple[tuple[str, int, int], ...], list[str], list[dict[str, Any]]]] = {}


def _history(data_root: str) -> tuple[list[str], list[dict[str, Any]]]:
    import pyarrow.parquet as pq

    root = Path(data_root) / "clean" / DATASET
    if not root.is_dir():
        raise RateCurveError(
            f"no {DATASET} data under {root}; run `python -m ingest.jobs.rates_sync`"
        )

    # Scan every partition. `dt=` is the *ingestion run date*, not the curve
    # date: a `--full` walk writes old history into new partitions, so stopping
    # at the first match could return a curve that is decades old.
    files = [path for part in sorted(root.glob("dt=*")) for path in sorted(part.glob("*.parquet"))]
    signature = tuple(
        (str(path), st.st_mtime_ns, st.st_size) for path in files for st in (path.stat(),)
    )
    cached = _HISTORY.get(data_root)
    if cached is not None and cached[0] == signature:
        return cached[1], cached[2]

    # Tie rule: when two rows carry the same date, the first one in partition,
    # file and row order wins.
    by_date: dict[str, dict[str, Any]] = {}
    for path in files:
        for row in pq.read_table(path).to_pylist():
            d = str(row.get("date") or "")
            if d and d not in by_date:
                by_date[d] = row
    dates = sorted(by_date)
    rows = [by_date[d] for d in dates]
    _HISTORY[data_root] = (signature, dates, rows)
    return dates, rows


@lru_cache(maxsize=64)
def _load_curve_cached(want: str, data_root: str) -> RateCurve:
    dates, rows = _history(data_root)
    # Newest date at or before ``want``; plain string order, as before.
    i = bisect.bisect_right(dates, want)
    if i == 0:
        raise RateCurveError(f"no {DATASET} row at or before {want}")
    return RateCurve.from_row(rows[i - 1])


def rate_for(
    on_or_before: date | str,
    T: float,
    data_root: str | os.PathLike[str] | None = None,
) -> float:
    """Discount rate (decimal) for maturity ``T`` years as of a date."""
    return load_curve(on_or_before, data_root).at(T)
