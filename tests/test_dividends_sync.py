"""dividends_sync: a second run on the same day must not double the dividends.

Each run lands the full dividend history for the day's partition. Before the
fix, a retry, a systemd restart or a hand run added a second file with the
same rows, and ``signals.spot`` then counted every dividend twice.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ingest.common.config import Settings
from ingest.common.logging_utils import JsonlLogger
from ingest.jobs import dividends_sync, read_partition
from tests.conftest import load_fixture

RUN_DATE = "2026-09-02"


def _settings(data_root: Path) -> Settings:
    return Settings(massive_api_key="test-key", data_root=data_root,
                    log_root=data_root / "logs")


def _args(**kw: Any) -> argparse.Namespace:
    base: dict[str, Any] = {"date": RUN_DATE, "force": False, "limit": None,
                            "dry_run": False, "underlying": None}
    base.update(kw)
    return argparse.Namespace(**base)


class _Client:
    """Stands in for MassiveClient: serves the frozen fixtures by path."""

    def __init__(self, *_a: Any, **_k: Any) -> None:
        pass

    def paginate(self, path: str, params: dict | None = None,
                 limit: int | None = None) -> Iterator[dict[str, Any]]:
        name = "dividends.json" if path.endswith("/dividends") else "splits.json"
        ticker = (params or {}).get("ticker")
        for rec in load_fixture(name)["results"]:
            yield {**rec, "ticker": ticker}


@pytest.fixture()
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Keep the env fallback in the tmp root too, so a writer that ignores
    # settings.data_root still cannot touch the real box.
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(dividends_sync, "MassiveClient", _Client)
    settings = _settings(tmp_path)

    def _run(**kw: Any) -> dict[str, Any]:
        logger = JsonlLogger(echo=False)
        try:
            return dividends_sync._main_fn(_args(**kw), settings, logger)
        finally:
            logger.close()

    return _run, settings


def _clean(root: Path, dataset: str) -> list[Path]:
    return sorted((root / "clean" / dataset / f"dt={RUN_DATE}").glob("*.parquet"))


def test_same_day_rerun_does_not_double_the_dividends(run, tmp_path: Path) -> None:
    from datetime import date

    run_fn, settings = run
    expected = len(load_fixture("dividends.json")["results"])
    run_fn()
    run_fn()

    rows = read_partition(settings, "dividends", date.fromisoformat(RUN_DATE))
    assert len(rows) == expected
    assert len(_clean(tmp_path, "dividends")) == 1
    assert len(_clean(tmp_path, "splits")) == 1


def test_each_ticker_keeps_its_own_file(run, tmp_path: Path) -> None:
    """One ticker's rerun must not move another ticker's file aside."""
    run_fn, _ = run
    run_fn(underlying="SPY,QQQ")
    run_fn(underlying="SPY")

    names = [p.name for p in _clean(tmp_path, "dividends")]
    assert len(names) == 2
    assert sum(n.startswith("dividends_sync-SPY-") for n in names) == 1
    assert sum(n.startswith("dividends_sync-QQQ-") for n in names) == 1


def test_a_limited_rerun_does_not_replace_the_full_history(run, tmp_path: Path) -> None:
    """--limit cuts the history short, so it must not replace a full file."""
    from datetime import date

    run_fn, settings = run
    run_fn()
    run_fn(limit=1)

    rows = read_partition(settings, "dividends", date.fromisoformat(RUN_DATE))
    ids = {r["dividend_id"] for r in rows}
    assert len(ids) == len(load_fixture("dividends.json")["results"])
    assert not (tmp_path / "_quarantine").exists()


def test_an_empty_answer_does_not_replace_the_full_history(
    run, tmp_path: Path, monkeypatch
) -> None:
    """An empty page from the vendor must not wipe the day's dividends."""
    from datetime import date

    run_fn, settings = run
    run_fn()

    class _Empty(_Client):
        def paginate(self, path, params=None, limit=None):
            return iter(())

    monkeypatch.setattr(dividends_sync, "MassiveClient", _Empty)
    run_fn()

    rows = read_partition(settings, "dividends", date.fromisoformat(RUN_DATE))
    assert len(rows) == len(load_fixture("dividends.json")["results"])
    assert not (tmp_path / "_quarantine").exists()


def test_raw_stays_append_only(run, tmp_path: Path) -> None:
    """Raw is the archive: every run's payload is kept."""
    run_fn, _ = run
    run_fn()
    run_fn()
    raw = tmp_path / "raw" / "dividends" / f"dt={RUN_DATE}"
    lines = sum(len(p.read_text(encoding="utf-8").splitlines())
                for p in raw.glob("*.jsonl"))
    assert lines == 2 * len(load_fixture("dividends.json")["results"])


def test_dry_run_writes_nothing(run, tmp_path: Path) -> None:
    run_fn, _ = run
    summary = run_fn(dry_run=True)
    assert summary["rows"] > 0
    assert not (tmp_path / "clean").exists()
    assert not (tmp_path / "raw").exists()
