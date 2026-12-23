"""The boot catch-up resumes the capture only while it should be running."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime
from types import SimpleNamespace

import pytest

from ingest.common import market_gate
from ingest.jobs import ws_boot_catchup as catchup


@pytest.fixture
def data_root(tmp_path):
    meta = tmp_path / "_meta"
    meta.mkdir()
    (meta / "holidays.json").write_text(json.dumps([
        {"date": "2026-12-24", "status": "early-close"},
        {"date": "2026-12-25", "status": "closed"},
    ]))
    return tmp_path


def _at(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp).replace(tzinfo=market_gate.ET)


@pytest.mark.parametrize("stamp, due", [
    ("2026-12-22T03:00:00", False),  # overnight: the timer will handle it
    ("2026-12-22T09:24:59", False),
    ("2026-12-22T09:25:00", True),
    ("2026-12-22T14:16:06", True),   # the reboot this exists for
    ("2026-12-22T16:34:59", True),
    ("2026-12-22T16:35:00", False),
    ("2026-12-26T12:00:00", False),  # Saturday
    ("2026-12-24T13:34:59", True),   # early close
    ("2026-12-24T13:35:00", False),
    ("2026-12-25T12:00:00", True),   # weekday holiday: liveness hold
    ("2026-12-25T15:57:00", False),
])
def test_capture_due(data_root, stamp, due) -> None:
    assert catchup.capture_due(_at(stamp), data_root) is due


@pytest.mark.parametrize("stamp, argv, rc, starts", [
    ("2026-12-22T14:16:06", [], 0, 1),
    ("2026-12-22T14:16:06", [], 5, 1),  # systemctl failure must surface
    ("2026-12-22T14:16:06", ["--dry-run"], 0, 0),
    ("2026-12-22T20:00:00", [], 0, 0),
])
def test_main_starts_the_capture_unit(
    data_root, monkeypatch, stamp, argv, rc, starts
) -> None:
    calls: list[list[str]] = []

    def run(cmd, **_kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, rc)

    monkeypatch.setattr(catchup.subprocess, "run", run)
    monkeypatch.setattr(catchup.market_gate, "now_et", lambda: _at(stamp))
    monkeypatch.setattr(catchup.Settings, "load",
                        lambda: SimpleNamespace(data_root=data_root))
    assert catchup.main(argv) == rc
    assert calls == [["systemctl", "--user", "start", "--no-block",
                      "massive-ws-minute-bars.service"]] * starts
