"""ingest.jobs.read_partition: the contract the polling jobs depend on.

These pin what callers see -- [] for a partition that has not landed, the
schema-validated rows when it has, and the loud failures for wrong reads --
so the helper can read the one partition directly instead of listing the
whole dataset first.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ingest.common import landing
from ingest.common.config import Settings
from ingest.jobs import read_partition
from ingest.schemas import SCHEMAS
from marketdata import catalog

DAY = date(2026, 9, 2)


def _settings(data_root: Path) -> Settings:
    return Settings(massive_api_key="k", data_root=data_root, log_root=data_root / "logs")


def _split(ticker: str) -> dict:
    return {"ticker": ticker, "split_id": f"id-{ticker}", "execution_date": "2026-09-02",
            "split_from": 1.0, "split_to": 2.0}


def _part(data_root: Path, dataset: str, day: date = DAY) -> Path:
    return data_root / "clean" / dataset / f"dt={day.isoformat()}"


def test_missing_partition_is_an_empty_list(tmp_path: Path) -> None:
    assert read_partition(_settings(tmp_path), "splits", DAY) == []


def test_missing_partition_with_other_dates_present(tmp_path: Path) -> None:
    landing.write_clean("splits", date(2026, 9, 1), [_split("SPY")], job="t",
                        data_root=tmp_path)
    assert read_partition(_settings(tmp_path), "splits", DAY) == []


def test_landed_partition_returns_every_file_in_order(tmp_path: Path) -> None:
    landing.write_clean("splits", DAY, [_split("AAA")], job="t", data_root=tmp_path)
    landing.write_clean("splits", DAY, [_split("BBB")], job="t", data_root=tmp_path)
    rows = read_partition(_settings(tmp_path), "splits", DAY)
    assert sorted(r["ticker"] for r in rows) == ["AAA", "BBB"]
    assert list(rows[0]) == SCHEMAS["splits"].names


def test_an_empty_partition_directory_raises(tmp_path: Path) -> None:
    _part(tmp_path, "splits").mkdir(parents=True)
    with pytest.raises(catalog.CatalogError, match="no parquet"):
        read_partition(_settings(tmp_path), "splits", DAY)


def test_a_file_named_like_a_partition_is_not_one(tmp_path: Path) -> None:
    path = _part(tmp_path, "splits")
    path.parent.mkdir(parents=True)
    path.write_text("not a directory", encoding="utf-8")
    assert read_partition(_settings(tmp_path), "splits", DAY) == []


def test_schema_mismatch_raises(tmp_path: Path) -> None:
    part = _part(tmp_path, "splits")
    part.mkdir(parents=True)
    pq.write_table(pa.table({"ticker": ["SPY"], "surprise": [1]}),
                   part / "t-1788321600000.parquet")
    with pytest.raises(catalog.SchemaError):
        read_partition(_settings(tmp_path), "splits", DAY)


def test_unknown_dataset_raises_even_when_nothing_landed(tmp_path: Path) -> None:
    with pytest.raises(catalog.CatalogError, match="unknown dataset"):
        read_partition(_settings(tmp_path), "no_such_dataset", DAY)


def test_asof_dataset_raises_only_once_landed(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    assert read_partition(settings, "contracts", DAY) == []
    part = _part(tmp_path, "contracts")
    part.mkdir(parents=True)
    (part / "contracts_sync-SPY-1788321600000.parquet").write_bytes(b"")
    with pytest.raises(catalog.CatalogError, match="read_asof"):
        read_partition(settings, "contracts", DAY)


def test_multi_source_dataset_needs_src_before_the_missing_shortcut(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    with pytest.raises(catalog.CatalogError, match="src="):
        read_partition(settings, "option_trades", DAY)
    assert read_partition(settings, "option_trades", DAY, src="rest") == []


def test_a_malformed_sibling_partition_does_not_break_this_read(tmp_path: Path) -> None:
    """Only the asked-for date is read. A stray folder for another date is
    coverage_audit's business, not a reason to fail an unrelated poll."""
    landing.write_clean("splits", DAY, [_split("SPY")], job="t", data_root=tmp_path)
    (tmp_path / "clean" / "splits" / "dt=not-a-date").mkdir()
    settings = _settings(tmp_path)
    assert [r["ticker"] for r in read_partition(settings, "splits", DAY)] == ["SPY"]
    assert read_partition(settings, "splits", date(2026, 9, 3)) == []


def test_one_read_does_not_list_the_whole_dataset(tmp_path: Path, monkeypatch) -> None:
    """Listing every partition to answer for one date made a loop over N
    dates cost N^2 directory reads."""
    landing.write_clean("splits", DAY, [_split("SPY")], job="t", data_root=tmp_path)

    def _no_listing(*a, **k):
        raise AssertionError("read_partition listed the whole dataset")

    monkeypatch.setattr(catalog, "list_partitions", _no_listing)
    settings = _settings(tmp_path)
    assert len(read_partition(settings, "splits", DAY)) == 1
    assert read_partition(settings, "splits", date(2026, 9, 3)) == []
