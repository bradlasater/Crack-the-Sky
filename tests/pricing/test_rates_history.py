"""Curve lookup rules that the history cache in ingest.common.rates must keep.

test_rates.py covers interpolation, the scan of every partition and the
per-(date, root) memo. These pin the rest of the lookup contract: which row
wins a tie on the same date, the exact "no row at or before" error, and
that a curve landed mid-process is seen for a date not looked up yet.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ingest.common import landing
from ingest.common import rates as rates_mod
from pricing.rates import RateCurveError, load_curve

ROW = {"date": "2026-08-28", "yield_1_month": 3.84, "yield_3_month": 3.90}


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    rates_mod.clear_curve_cache()


def _land(root: Path, run_dt: date, *rows: dict) -> Path:
    return landing.write_clean(
        "treasury_yields", run_dt, list(rows), job="rates_sync", data_root=root
    )


def test_tie_on_date_keeps_the_row_from_the_first_partition(tmp_path: Path) -> None:
    """Partitions are walked in name order; a later duplicate date loses."""
    _land(tmp_path, date(2026, 9, 1), dict(ROW, yield_1_month=1.00))
    _land(tmp_path, date(2026, 9, 2), dict(ROW, yield_1_month=2.00))
    assert load_curve("2026-08-31", tmp_path).at(1 / 12) == pytest.approx(0.01)


def test_tie_on_date_inside_one_file_keeps_the_first_row(tmp_path: Path) -> None:
    _land(tmp_path, date(2026, 9, 1), dict(ROW, yield_1_month=1.00), dict(ROW, yield_1_month=2.00))
    assert load_curve("2026-08-31", tmp_path).at(1 / 12) == pytest.approx(0.01)


def test_tie_across_files_in_one_partition_keeps_the_first_file(tmp_path: Path) -> None:
    first = _land(tmp_path, date(2026, 9, 1), dict(ROW, yield_1_month=1.00))
    second = _land(tmp_path, date(2026, 9, 1), dict(ROW, yield_1_month=2.00))
    assert sorted([first.name, second.name]) == [first.name, second.name]
    assert load_curve("2026-08-31", tmp_path).at(1 / 12) == pytest.approx(0.01)


def test_rows_with_no_date_are_ignored(tmp_path: Path) -> None:
    _land(tmp_path, date(2026, 9, 1), dict(ROW, date=None, yield_1_month=9.0), ROW)
    assert load_curve("2026-08-31", tmp_path).date == "2026-08-28"


def test_no_row_at_or_before_error_is_exact(tmp_path: Path) -> None:
    _land(tmp_path, date(2026, 9, 1), ROW)
    with pytest.raises(RateCurveError) as exc:
        load_curve("2026-08-27", tmp_path)
    assert str(exc.value) == "no treasury_yields row at or before 2026-08-27"


def test_missing_dataset_error_is_exact(tmp_path: Path) -> None:
    with pytest.raises(RateCurveError) as exc:
        load_curve("2026-08-27", tmp_path)
    root = tmp_path / "clean" / "treasury_yields"
    assert str(exc.value) == (
        f"no treasury_yields data under {root}; run `python -m ingest.jobs.rates_sync`"
    )


def test_a_curve_landed_mid_process_is_seen_for_a_new_date(tmp_path: Path) -> None:
    """Only dates already looked up are memoised. A date asked for the first
    time after a new curve lands must see that curve without a cache clear,
    as it did when every new date re-read the warehouse."""
    _land(tmp_path, date(2026, 9, 1), ROW)
    assert load_curve("2026-08-29", tmp_path).date == "2026-08-28"
    _land(tmp_path, date(2026, 9, 2), dict(ROW, date="2026-08-31", yield_1_month=2.00))
    assert load_curve("2026-09-01", tmp_path).date == "2026-08-31"


def test_a_file_rewritten_in_place_is_seen_for_a_new_date(tmp_path: Path) -> None:
    path = _land(tmp_path, date(2026, 9, 1), ROW)
    assert load_curve("2026-08-29", tmp_path).date == "2026-08-28"
    rows = pq.read_table(path).to_pylist()
    rows.append(dict(rows[0], date="2026-08-31"))
    pq.write_table(pa.Table.from_pylist(rows, schema=pq.read_schema(path)), path)
    assert load_curve("2026-09-01", tmp_path).date == "2026-08-31"


def test_new_dates_reuse_the_parsed_history(tmp_path: Path, monkeypatch) -> None:
    """An archive rebuild asks for a new date every session. Each new date
    used to re-read the whole treasury_yields history (~0.12 s a date on the
    real 1962+ file set); the parsed history is now read once per root and
    file set."""
    _land(tmp_path, date(2026, 9, 1), ROW)
    _land(tmp_path, date(2026, 9, 2), dict(ROW, date="2026-08-31"))
    reads = 0
    real = pq.read_table

    def counting(*a, **kw):  # noqa: ANN002, ANN003, ANN202
        nonlocal reads
        reads += 1
        return real(*a, **kw)

    monkeypatch.setattr(pq, "read_table", counting)
    for day in range(1, 31):
        load_curve(date(2026, 9, day), tmp_path)
    assert reads == 2
