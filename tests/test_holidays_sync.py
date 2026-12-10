"""holidays_sync: an empty answer must fail the run and keep the old calendar.

Every job's market gate reads ``_meta/holidays.json``. The job used to write
whatever the API returned, so one empty response wiped every known holiday,
and on the next holiday all jobs would run against a closed market.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from ingest.common.config import Settings
from ingest.common.logging_utils import JsonlLogger
from ingest.jobs import holidays_sync
from tests.conftest import load_fixture

OLD = [{"date": "2026-11-26", "exchange": "NYSE", "name": "Thanksgiving",
        "status": "closed"}]


def _args(**kw: Any) -> argparse.Namespace:
    base: dict[str, Any] = {"date": "2026-09-06", "force": True, "limit": None,
                            "dry_run": False, "underlying": None}
    base.update(kw)
    return argparse.Namespace(**base)


@pytest.fixture()
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Keep the env fallback in the tmp root too, so a writer that ignores
    # settings.data_root still cannot touch the real box.
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    meta = tmp_path / "_meta" / "holidays.json"
    meta.parent.mkdir(parents=True)
    meta.write_text(json.dumps(OLD), encoding="utf-8")
    settings = Settings(massive_api_key="test-key", data_root=tmp_path,
                        log_root=tmp_path / "logs")

    def _run(body: Any, **kw: Any) -> dict[str, Any]:
        class _Client:
            def __init__(self, *_a: Any, **_k: Any) -> None:
                pass

            def get(self, path: str, params: dict | None = None) -> Any:
                return body

        monkeypatch.setattr(holidays_sync, "MassiveClient", _Client)
        logger = JsonlLogger(echo=False)
        try:
            return holidays_sync._main_fn(_args(**kw), settings, logger)
        finally:
            logger.close()

    return _run, meta


@pytest.mark.parametrize("body", [
    [],
    {"results": []},
    {"results": None},
    {},
    [{"exchange": "NYSE", "name": "no date"}],
], ids=["empty-list", "empty-results", "null-results", "no-results", "no-dates"])
def test_empty_answer_fails_and_keeps_the_old_file(run, body) -> None:
    run_fn, meta = run
    with pytest.raises(RuntimeError, match="no holidays"):
        run_fn(body)
    assert json.loads(meta.read_text(encoding="utf-8")) == OLD


def test_empty_answer_still_lands_the_raw_body(run, tmp_path: Path) -> None:
    """Raw is the archive: it must show what the vendor sent on a bad day."""
    run_fn, _ = run
    with pytest.raises(RuntimeError):
        run_fn({"results": [], "status": "OK"})
    raw = list((tmp_path / "raw" / "holidays").glob("dt=*/*.jsonl"))
    assert len(raw) == 1
    assert json.loads(raw[0].read_text(encoding="utf-8")) == {
        "results": [], "status": "OK",
    }


def test_empty_answer_fails_a_dry_run_too(run) -> None:
    run_fn, meta = run
    with pytest.raises(RuntimeError, match="no holidays"):
        run_fn([], dry_run=True)
    assert json.loads(meta.read_text(encoding="utf-8")) == OLD


def test_real_answer_replaces_the_file(run) -> None:
    run_fn, meta = run
    body = load_fixture("holidays_upcoming_2026.json")
    summary = run_fn(body)
    written = json.loads(meta.read_text(encoding="utf-8"))
    assert summary == {"rows": len(body)}
    assert len(written) == len(body)
    assert {r["date"] for r in written} == {r["date"] for r in body}
