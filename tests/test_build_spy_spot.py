"""Tests for scripts/build_spy_spot.py, the spy_spot archive rebuild.

Offline, against fixture partitions written with ``landing.write_clean``.
The behaviours pinned: sessions come from the verified calendar, or from the
union of the two source datasets when there is none; built dates are skipped
unless ``--force``; a failed date does not end the walk but makes the exit
status 1; and the calibration report is rewritten from what is on disk in
every case, ``--calibrate-only`` included.
"""

from __future__ import annotations

import importlib.util
import json
from datetime import date
from pathlib import Path
from types import ModuleType

import pytest

from ingest.common import landing
from ingest.common.config import Settings

ROOT = Path(__file__).resolve().parents[1]
BOTH = date(2026, 9, 1)        # SPY day bar and term structure
PARITY = date(2026, 9, 2)      # term structure only
BARS = date(2026, 9, 3)        # day bar only
CLOSE = 765.16


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "build_spy_spot", ROOT / "scripts" / "build_spy_spot.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    mod = _load()
    settings = Settings(massive_api_key="k", data_root=tmp_path, log_root=tmp_path / "logs")
    monkeypatch.setattr(mod.Settings, "load", lambda: settings)
    monkeypatch.setattr(mod, "load_calendar", lambda _root: {})
    return mod


def _bar(root: Path, d: date, close: float = CLOSE) -> None:
    landing.write_clean(
        "underlying_day_bars", d,
        [{"ticker": "SPY", "start_ms": 1, "open": close, "high": close, "low": close,
          "close": close, "volume": 1.0, "vwap": close, "transactions": 1}],
        job="grouped_daily", data_root=root,
    )


def _term(root: Path, d: date, forward: float = 765.51) -> None:
    expiry = date.fromordinal(d.toordinal() + 2)
    landing.write_clean(
        "atm_term_structure", d,
        [{"date": d.isoformat(), "underlying": "SPY", "expiration_date": expiry.isoformat(),
          "dte": 2, "t_years": 2 / 365.0, "daycount": "act/365", "forward": forward,
          "atm_strike": forward, "call_price": 1.0, "put_price": 1.0, "call_iv": 0.1,
          "put_iv": 0.1, "atm_iv": 0.1, "rate": 0.04, "pairs": 3, "method": "parity",
          "src": "day_bars"}],
        job="term_structure", data_root=root,
    )


def _seed(root: Path) -> None:
    _bar(root, BOTH)
    _term(root, BOTH)
    _term(root, PARITY)
    _bar(root, BARS)


def _built(root: Path) -> list[date]:
    base = root / "clean" / "spy_spot"
    return sorted(date.fromisoformat(p.name[3:]) for p in base.glob("dt=*")
                  if any(p.glob("*.parquet")))


def _calibration(root: Path) -> dict:
    return json.loads((root / "_meta" / "spy_spot_calibration.json").read_text())


def test_walks_the_source_union_and_writes_calibration(script: ModuleType, tmp_path: Path) -> None:
    _seed(tmp_path)
    assert script.main([]) == 0
    assert _built(tmp_path) == [BOTH, PARITY, BARS]
    report = _calibration(tmp_path)
    assert report["n_rows"] == 3
    assert report["n_overlap"] == 1          # only BOTH has a bar and a proxy

    from marketdata.catalog import read_partition
    srcs = {d: read_partition("spy_spot", d, tmp_path).to_pylist()[0]["src"]
            for d in (BOTH, PARITY, BARS)}
    assert srcs == {BOTH: "bars", PARITY: "parity", BARS: "bars"}


def test_calendar_and_range_choose_the_sessions(
    script: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path)
    calendar = {BOTH.isoformat(): True, PARITY.isoformat(): False, BARS.isoformat(): True}
    monkeypatch.setattr(script, "load_calendar", lambda _root: calendar)
    assert script.main(["--end", BOTH.isoformat()]) == 0
    assert _built(tmp_path) == [BOTH]
    assert script.main(["--start", PARITY.isoformat()]) == 0
    assert _built(tmp_path) == [BOTH, BARS]   # PARITY is not a session here


def test_built_dates_are_skipped_unless_force(
    script: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed(tmp_path)
    assert script.main([]) == 0
    capsys.readouterr()
    calls: list[date] = []
    real = script.build_for_date

    def spy(settings: Settings, d: date, **kw: object) -> object:
        calls.append(d)
        return real(settings, d, **kw)

    monkeypatch.setattr(script, "build_for_date", spy)
    assert script.main([]) == 0
    assert calls == []
    assert "skipped=3" in capsys.readouterr().out
    assert script.main(["--force"]) == 0
    assert calls == [BOTH, PARITY, BARS]
    assert _built(tmp_path) == [BOTH, PARITY, BARS]


def test_a_failed_date_does_not_end_the_walk(
    script: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed(tmp_path)
    real = script.build_for_date

    def flaky(settings: Settings, d: date, **kw: object) -> object:
        if d == PARITY:
            raise ValueError("bad partition")
        return real(settings, d, **kw)

    monkeypatch.setattr(script, "build_for_date", flaky)
    assert script.main([]) == 1
    assert _built(tmp_path) == [BOTH, BARS]
    # The report still matches what did land.
    assert _calibration(tmp_path)["n_rows"] == 2
    err = capsys.readouterr().err
    assert "FAIL  2026-09-02: ValueError: bad partition" in err


def test_a_session_with_no_source_is_empty_not_failed(
    script: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _bar(tmp_path, BOTH)
    monkeypatch.setattr(script, "load_calendar",
                        lambda _root: {BOTH.isoformat(): True, PARITY.isoformat(): True})
    assert script.main([]) == 0
    assert _built(tmp_path) == [BOTH]
    assert "empty=1 failed=0" in capsys.readouterr().out


def test_calibrate_only_skips_the_walk(
    script: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path)
    assert script.main([]) == 0
    (tmp_path / "_meta" / "spy_spot_calibration.json").unlink()

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("--calibrate-only must not build dates")

    monkeypatch.setattr(script, "build_for_date", boom)
    assert script.main(["--calibrate-only"]) == 0
    assert _calibration(tmp_path)["n_rows"] == 3
