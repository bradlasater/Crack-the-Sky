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
from pricing.rates import RateCurveError, load_curve, load_session_curve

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


# ---------------------------------------------------------------------------
# load_session_curve: what the daily job for a session could see
# ---------------------------------------------------------------------------

def _curve(d: str) -> dict:
    return dict(ROW, date=d)


def test_a_rebuild_does_not_see_a_curve_that_landed_later(tmp_path: Path) -> None:
    """Session 09-10 was priced on 09-11, when 09-09 was the newest curve."""
    _land(tmp_path, date(2026, 9, 11), _curve("2026-09-09"))
    assert load_session_curve(date(2026, 9, 10), tmp_path).date == "2026-09-09"
    _land(tmp_path, date(2026, 9, 14), _curve("2026-09-10"))
    rates_mod.clear_curve_cache()
    assert load_session_curve(date(2026, 9, 10), tmp_path).date == "2026-09-09"
    # The plain lookup still finds the newest one, as the live jobs need.
    assert load_curve(date(2026, 9, 10), tmp_path).date == "2026-09-10"


def test_a_friday_session_is_priced_on_saturday(tmp_path: Path) -> None:
    """No curve lands on a Saturday, so Friday's job has Friday morning's."""
    _land(tmp_path, date(2026, 9, 18), _curve("2026-09-16"))
    _land(tmp_path, date(2026, 9, 21), _curve("2026-09-17"), _curve("2026-09-18"))
    assert load_session_curve(date(2026, 9, 18), tmp_path).date == "2026-09-16"


def test_history_loaded_in_one_go_gets_an_estimated_landing_date(tmp_path: Path) -> None:
    """The partition says 2026-09-01 for a 2023 curve. The live lag says two
    curve dates later, which also steps over Columbus Day (2023-10-09)."""
    days = ["2023-10-04", "2023-10-05", "2023-10-06", "2023-10-10", "2023-10-11", "2023-10-12"]
    _land(tmp_path, date(2026, 9, 1), *map(_curve, days))
    got = {d: load_session_curve(date(2023, 10, d), tmp_path).date[-2:] for d in (6, 9, 10, 11)}
    assert got == {6: "04", 9: "05", 10: "06", 11: "10"}


def test_no_curve_landed_in_time_is_an_error(tmp_path: Path) -> None:
    _land(tmp_path, date(2026, 9, 14), _curve("2026-09-10"))
    with pytest.raises(RateCurveError, match="had landed by 2026-09-11"):
        load_session_curve(date(2026, 9, 10), tmp_path)
