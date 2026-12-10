"""underlying_bars: one clean file per ticker per session, however often it runs.

After a Monday holiday, Tuesday's T-1 is Friday again, so the job can process
one session twice. Each run used to add a clean file, and a whole-partition
read then returned every minute bar twice.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from ingest.common.config import Settings
from ingest.common.logging_utils import JsonlLogger
from ingest.jobs import underlying_bars as ub
from tests.conftest import load_fixture

RUN_DATE = "2026-08-28"


def _settings(data_root: Path) -> Settings:
    return Settings(massive_api_key="test-key", data_root=data_root,
                    log_root=data_root / "logs")


def _args(**kw: Any) -> argparse.Namespace:
    base: dict[str, Any] = {"date": RUN_DATE, "force": False, "limit": None,
                            "dry_run": False, "underlying": None}
    base.update(kw)
    return argparse.Namespace(**base)


class _Client:
    """Stands in for MassiveClient: the frozen SPY minute-aggs fixture."""

    def __init__(self, *_a: Any, **_k: Any) -> None:
        pass

    def get(self, path: str, params: dict | None = None) -> dict[str, Any]:
        return load_fixture("aggs_spy_minute.json")


@pytest.fixture()
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Keep the env fallback in the tmp root too, so a writer that ignores
    # settings.data_root still cannot touch the real box.
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(ub, "MassiveClient", _Client)
    settings = _settings(tmp_path)

    def _run(**kw: Any) -> dict[str, Any]:
        logger = JsonlLogger(echo=False)
        try:
            return ub._main_fn(_args(**kw), settings, logger)
        finally:
            logger.close()

    return _run


def _files(root: Path, zone: str, pattern: str) -> list[Path]:
    part = root / zone / "underlying_minute_bars" / f"dt={RUN_DATE}"
    return sorted(part.glob(pattern))


def test_rerun_for_the_same_session_replaces_the_clean_file(run, tmp_path: Path) -> None:
    bars = len(load_fixture("aggs_spy_minute.json")["results"])
    run()
    run()

    assert len(_files(tmp_path, "clean", "*.parquet")) == 1
    raw_lines = sum(len(p.read_text(encoding="utf-8").splitlines())
                    for p in _files(tmp_path, "raw", "*.jsonl"))
    assert raw_lines == 2 * bars, "raw is the archive and keeps every payload"


def test_each_ticker_keeps_its_own_file(run, tmp_path: Path) -> None:
    run(underlying="SPY,QQQ")
    run(underlying="SPY")

    names = [p.name for p in _files(tmp_path, "clean", "*.parquet")]
    assert len(names) == 2
    assert sum(n.startswith("underlying_bars-SPY-") for n in names) == 1
    assert sum(n.startswith("underlying_bars-QQQ-") for n in names) == 1


def test_dry_run_writes_nothing(run, tmp_path: Path) -> None:
    summary = run(dry_run=True)
    assert summary["rows"] == len(load_fixture("aggs_spy_minute.json")["results"])
    assert not (tmp_path / "clean").exists()
    assert not (tmp_path / "raw").exists()
