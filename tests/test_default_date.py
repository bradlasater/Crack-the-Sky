"""The T-1 ``--date`` default that the morning jobs add before ``run_job``.

Two bugs lived in copies of this code. A copy that only checked for a bare
``--date`` token missed the one-token ``--date=YYYY-MM-DD`` form, so the
appended default won and a hand rebuild wrote the wrong day. A copy that
called ``previous_trading_day`` without a data root read the holiday calendar
under ``os.environ``'s DATA_ROOT only, so a root that is set only in .env
used the wrong calendar.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from ingest.common import cli, market_gate
from ingest.jobs import grouped_daily, reconcile, underlying_bars


@pytest.fixture()
def env_only_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A DATA_ROOT set only in ./.env whose calendar closes Monday 2026-09-07.

    Run on Tuesday 2026-09-08, T-1 must skip that Monday and return Friday
    2026-09-04. The default root has no such holiday, so a default computed
    against it returns the Monday.
    """
    data = tmp_path / "data"
    meta = data / "_meta"
    meta.mkdir(parents=True)
    (meta / "holidays.json").write_text(json.dumps([
        {"date": "2026-09-07", "exchange": "NYSE",
         "name": "Labor Day", "status": "closed"}
    ]), encoding="utf-8")
    (tmp_path / ".env").write_text(f"DATA_ROOT={data}\n", encoding="utf-8")
    monkeypatch.delenv("DATA_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(market_gate, "today_et", lambda: date(2026, 9, 8))
    return data


def _capture_argv(monkeypatch: pytest.MonkeyPatch, module) -> dict:
    seen: dict = {}
    monkeypatch.setattr(module, "run_job",
                        lambda job, fn, argv: seen.setdefault("argv", argv))
    return seen


# ---------------------------------------------------------------------------
# The helper
# ---------------------------------------------------------------------------

def test_helper_appends_t_minus_1_against_the_configured_root(env_only_root) -> None:
    assert cli.with_default_date(["--dry-run"]) == [
        "--dry-run", "--date", "2026-09-04",
    ]


@pytest.mark.parametrize("given", [
    ["--date", "2026-08-28"],
    ["--date=2026-08-28"],
    ["--dry-run", "--date=2026-08-28", "--force"],
])
def test_helper_keeps_an_explicit_date(env_only_root, given: list[str]) -> None:
    assert cli.with_default_date(given) == given


def test_helper_does_not_change_the_callers_list(env_only_root) -> None:
    argv = ["--dry-run"]
    cli.with_default_date(argv)
    assert argv == ["--dry-run"]


# ---------------------------------------------------------------------------
# The jobs that use it
# ---------------------------------------------------------------------------

def test_grouped_daily_default_uses_the_configured_root(
    env_only_root, monkeypatch
) -> None:
    seen = _capture_argv(monkeypatch, grouped_daily)
    grouped_daily.main([])
    assert seen["argv"] == ["--date", "2026-09-04"]


def test_grouped_daily_keeps_an_equals_style_date(env_only_root, monkeypatch) -> None:
    seen = _capture_argv(monkeypatch, grouped_daily)
    grouped_daily.main(["--date=2026-08-28", "--all"])
    assert seen["argv"] == ["--date=2026-08-28"]


def test_underlying_bars_prev_day_uses_the_configured_root(
    env_only_root, monkeypatch
) -> None:
    seen = _capture_argv(monkeypatch, underlying_bars)
    underlying_bars.main(["--prev-trading-day"])
    assert seen["argv"] == ["--date", "2026-09-04"]


def test_underlying_bars_keeps_an_equals_style_date(env_only_root, monkeypatch) -> None:
    seen = _capture_argv(monkeypatch, underlying_bars)
    underlying_bars.main(["--prev-trading-day", "--date=2026-08-28"])
    assert seen["argv"] == ["--date=2026-08-28"]


def test_underlying_bars_without_the_flag_adds_no_date(env_only_root, monkeypatch) -> None:
    """Without --prev-trading-day the run date stays today, as before."""
    seen = _capture_argv(monkeypatch, underlying_bars)
    underlying_bars.main(["--dry-run"])
    assert seen["argv"] == ["--dry-run"]


def test_reconcile_default_uses_the_configured_root(env_only_root, monkeypatch) -> None:
    seen = _capture_argv(monkeypatch, reconcile)
    reconcile.main(["--dry-run"])
    assert seen["argv"] == ["--dry-run", "--date", "2026-09-04"]
