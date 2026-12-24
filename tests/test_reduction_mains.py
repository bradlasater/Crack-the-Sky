"""Entry points of the four scheduled T-1 reductions.

``term_structure``, ``surface``, ``spy_spot`` and ``rv_forecast`` run every
weekday from a timer. What protects them is the shape of ``_main_fn``: an
empty session must raise, so ``run_job`` exits 1 and pings ``/fail``;
``--dry-run`` must write nothing; a normal run must leave exactly one file in
the partition. A refactor that returned ``{"rows": 0}`` on an empty session
would keep a dead reduction green, so these tests call the real functions
against a small warehouse on disk.

``main()`` is tested for the ``--date`` default too: an explicit date in
either argparse form must win, and the T-1 default must use the DATA_ROOT
that ``Settings.load()`` would use, which includes one set only in ``.env``.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import date, datetime
from pathlib import Path
from types import ModuleType

import pyarrow.parquet as pq
import pytest

from ingest.common import cli, landing, market_gate
from ingest.common.config import Settings
from ingest.common.logging_utils import JsonlLogger
from ingest.common.rates import clear_curve_cache
from pricing import surface, term_structure
from pricing.bsm import price
from signals import har_rv, spot
from tests.conftest import load_fixture

# Inside attested history in the trading_days.json fixture (through
# 2026-09-04), so the hybrid counts sessions and never falls back.
DAY = date(2026, 8, 28)
EXPIRY = date(2026, 9, 25)
LAST_MINUTE_NS = int(datetime(2026, 8, 28, 15, 59, tzinfo=market_gate.ET).timestamp()) * 10**9
F = 7700.0
VOL = 0.18
R = 0.04
CURVE = {
    "date": "2026-08-26",
    "yield_1_month": 3.84, "yield_3_month": 3.90, "yield_1_year": 4.15,
    "yield_2_year": 4.34, "yield_5_year": 4.48, "yield_10_year": 4.73,
    "yield_30_year": 5.22,
}

MODULES = {
    "term_structure": term_structure,
    "surface": surface,
    "spy_spot": spot,
    "rv_forecast": har_rv,
}


def _sym(root: str, expiry: date, kind: str, strike: float) -> str:
    return (f"O:{root}{expiry:%y%m%d}{'C' if kind == 'call' else 'P'}"
            f"{int(round(strike * 1000)):08d}")


def _chain_bars() -> list[dict]:
    """A skewed SPXW chain wide enough for the surface fit."""
    t = (EXPIRY - DAY).days / 365.0
    bars = []
    for k in (float(x) for x in range(7300, 8101, 25)):
        vol = VOL - 0.15 * math.log(k / F)
        for kind in ("call", "put"):
            bars.append({"ticker": _sym("SPXW", EXPIRY, kind, k),
                         "close": float(price(F, k, t, R, vol, kind, q=R)),
                         "window_start_ns": LAST_MINUTE_NS, "src": "flatfile"})
    return bars


def _spots(n: int) -> list[float]:
    """Deterministic spots with slowly varying daily vol."""
    out = [760.0]
    for t in range(1, n):
        vol_t = 0.01 * (1.0 + 0.6 * math.sin(t / 17.0))
        out.append(out[-1] * math.exp(vol_t if t % 2 else -vol_t))
    return out


def _calendar_and_curve(root: Path) -> None:
    """What every reduction needs before it can say a session is empty."""
    meta = root / "_meta"
    meta.mkdir(parents=True, exist_ok=True)
    for name, fixture in (("trading_days.json", "trading_days.json"),
                          ("holidays.json", "holidays_upcoming_2026.json")):
        (meta / name).write_text(json.dumps(load_fixture(fixture)), encoding="utf-8")
    (root / "raw" / "holidays" / "dt=2026-09-06").mkdir(parents=True, exist_ok=True)
    # Wednesday's curve lands on Friday, in time for the job that prices Friday.
    landing.write_clean("treasury_yields", DAY, [CURVE],
                        job="rates_sync", data_root=root)


def _seed(job: str, root: Path) -> date:
    """Land the inputs ``job`` needs for one session; return that session."""
    if job in ("term_structure", "surface"):
        landing.write_clean("option_minute_bars", DAY, _chain_bars(),
                            job="flatfile_pull", data_root=root)
        return DAY
    if job == "spy_spot":
        landing.write_clean(
            "underlying_day_bars", DAY,
            [{"ticker": "SPY", "start_ms": 1, "open": 765.0, "high": 765.0,
              "low": 765.0, "close": 765.0, "volume": 1.0, "vwap": 765.0,
              "transactions": 1}],
            job="grouped_daily", data_root=root,
        )
        return DAY
    # rv_forecast: enough spy_spot history for the walk-forward fit. Real
    # sessions from the fixture calendar, so every row is adjacent to the
    # one before it and no return is voided.
    attested = load_fixture("trading_days.json")
    sessions = [date.fromisoformat(k) for k in sorted(attested) if attested[k]][-160:]
    for d, s in zip(sessions, _spots(len(sessions)), strict=True):
        landing.write_clean("spy_spot", d, [{"date": d.isoformat(), "spot": s,
                                             "src": "bars"}],
                            job="spy_spot", data_root=root)
    return sessions[-1]


def _settings(root: Path) -> Settings:
    return Settings(massive_api_key="k", data_root=root, log_root=root / "logs")


def _args(d: date, *, dry_run: bool) -> argparse.Namespace:
    return argparse.Namespace(date=d.isoformat(), underlying=None, dry_run=dry_run)


def _logger() -> JsonlLogger:
    return JsonlLogger(None, echo=False)


def _files(root: Path, mod: ModuleType, d: date) -> list[Path]:
    part = root / "clean" / mod.DATASET / f"dt={d.isoformat()}"
    return sorted(part.glob("*.parquet")) if part.is_dir() else []


# ---------------------------------------------------------------------------
# _main_fn: fail loud, dry run, one file
# ---------------------------------------------------------------------------

EMPTY_ERRORS = {
    "term_structure": term_structure.TermStructureError,
    "surface": surface.SurfaceError,
    "spy_spot": spot.SpotError,
    "rv_forecast": har_rv.RvForecastError,
}


@pytest.mark.parametrize("job", sorted(MODULES))
def test_an_empty_session_raises(job: str, tmp_path: Path) -> None:
    """The raise is what turns a session with no input into exit 1 + /fail."""
    _calendar_and_curve(tmp_path)
    mod = MODULES[job]
    with pytest.raises(EMPTY_ERRORS[job], match="no "):
        mod._main_fn(_args(DAY, dry_run=False), _settings(tmp_path), _logger())
    assert _files(tmp_path, mod, DAY) == []


@pytest.mark.parametrize("job", sorted(MODULES))
def test_dry_run_writes_nothing(job: str, tmp_path: Path) -> None:
    _calendar_and_curve(tmp_path)
    d = _seed(job, tmp_path)
    mod = MODULES[job]
    summary = mod._main_fn(_args(d, dry_run=True), _settings(tmp_path), _logger())
    assert summary["rows"] > 0
    assert not (tmp_path / "clean" / mod.DATASET).exists()


@pytest.mark.parametrize("job", ["term_structure", "surface"])
def test_a_later_rerun_uses_the_same_rate_curve(job: str, tmp_path: Path) -> None:
    """A rebuild must not price a session off a curve that came out after it."""
    _calendar_and_curve(tmp_path)
    d = _seed(job, tmp_path)
    mod = MODULES[job]

    def rates() -> list[float]:
        clear_curve_cache()
        mod._main_fn(_args(d, dry_run=False), _settings(tmp_path), _logger())
        [path] = _files(tmp_path, mod, d)
        return pq.read_table(path, columns=["rate"])["rate"].to_pylist()

    before = rates()
    landing.write_clean("treasury_yields", date(2026, 9, 1),
                        [dict(CURVE, date=d.isoformat(), yield_1_month=9.0, yield_3_month=9.0)],
                        job="rates_sync", data_root=tmp_path)
    assert rates() == before


@pytest.mark.parametrize("job", sorted(MODULES))
def test_a_run_writes_one_file_and_a_rerun_replaces_it(job: str, tmp_path: Path) -> None:
    _calendar_and_curve(tmp_path)
    d = _seed(job, tmp_path)
    mod = MODULES[job]
    summary = mod._main_fn(_args(d, dry_run=False), _settings(tmp_path), _logger())
    assert summary["rows"] > 0
    first = _files(tmp_path, mod, d)
    assert len(first) == 1
    mod._main_fn(_args(d, dry_run=False), _settings(tmp_path), _logger())
    assert len(_files(tmp_path, mod, d)) == 1


@pytest.mark.parametrize("job", sorted(MODULES))
def test_main_exits_1_and_pings_fail_on_an_empty_session(
    job: str, tmp_path: Path, monkeypatch
) -> None:
    """The whole path a timer takes: run_job turns the raise into exit 1."""
    _calendar_and_curve(tmp_path)
    monkeypatch.chdir(tmp_path)  # Settings.load() reads ./.env
    monkeypatch.setenv("MASSIVE_API_KEY", "k")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("LOG_ROOT", str(tmp_path / "logs"))
    pings: list[str] = []
    monkeypatch.setattr(cli, "ping", lambda _url, suffix="", *_a, **_k: pings.append(suffix))
    with pytest.raises(SystemExit) as exc:
        MODULES[job].main(["--date", DAY.isoformat(), "--force"])
    assert exc.value.code == 1
    assert pings[-1] == "/fail"


# ---------------------------------------------------------------------------
# main(): the --date default
# ---------------------------------------------------------------------------


def _capture_argv(mod: ModuleType, monkeypatch) -> dict:
    seen: dict = {}
    monkeypatch.setattr(mod, "run_job", lambda _job, _fn, argv: seen.setdefault("argv", argv))
    return seen


@pytest.mark.parametrize("job", sorted(MODULES))
@pytest.mark.parametrize("argv", [
    ["--date=2026-09-01"],
    ["--date", "2026-09-01"],
    ["--dry-run", "--date=2026-09-01"],
])
def test_an_explicit_date_is_not_overridden(job: str, argv: list[str], monkeypatch) -> None:
    """``--date=D`` is one argv token. A bare ``"--date" in argv`` misses it,
    the T-1 default is appended, and argparse keeps the last value: a manual
    rebuild of D would build and overwrite T-1 instead."""
    seen = _capture_argv(MODULES[job], monkeypatch)
    MODULES[job].main(list(argv))
    assert seen["argv"] == argv


@pytest.mark.parametrize("job", sorted(MODULES))
def test_the_default_date_uses_a_data_root_set_only_in_dotenv(
    job: str, tmp_path: Path, monkeypatch
) -> None:
    """main() picks T-1 before run_job calls Settings.load(), so it must read
    DATA_ROOT the way Settings.load() does, .env included. Otherwise T-1 is
    found on some other root's holiday calendar."""
    data = tmp_path / "data"
    (data / "_meta").mkdir(parents=True)
    # A closure on an ordinary Wednesday that only this root's calendar knows,
    # so the test cannot pass by accident against any other calendar.
    (data / "_meta" / "holidays.json").write_text(json.dumps([
        {"date": "2026-07-15", "exchange": "NYSE", "name": "test closure",
         "status": "closed"},
    ]), encoding="utf-8")
    (tmp_path / ".env").write_text(f"DATA_ROOT={data}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATA_ROOT", raising=False)
    # Where a bare previous_trading_day(today) would look: an empty root,
    # never the box's real one.
    monkeypatch.setattr(market_gate, "_default_data_root",
                        lambda: tmp_path / "not-configured")
    monkeypatch.setattr(market_gate, "today_et", lambda: date(2026, 7, 16))
    seen = _capture_argv(MODULES[job], monkeypatch)
    MODULES[job].main([])
    assert seen["argv"] == ["--date", "2026-07-14"]
