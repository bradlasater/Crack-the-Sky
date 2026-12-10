"""Tests for scripts/purge_foreign_roots.py.

The script rewrites landed clean data, so each case is run against a real
tree on disk: clean files, mixed files, all-foreign files and zero-row files
in ``option_trades``; a mixed snapshot with its paired ``forwards`` file; the
verify step that leaves an unexplained forwards file alone; the dry-run
default; and what ``--apply`` must leave behind (a hard link in quarantine,
the same file name in clean/, and a receipt line per change).
"""

from __future__ import annotations

import importlib.util
import json
from datetime import date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ingest.jobs import forward_from_parity

ROOT = Path(__file__).resolve().parents[1]
DAY = "2026-11-18"
EXPIRY = "2026-12-18"
SPXO_ONLY_EXPIRY = "2026-12-24"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "purge_foreign_roots", ROOT / "scripts" / "purge_foreign_roots.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def purge() -> ModuleType:
    return _load()


@pytest.fixture()
def saturday(purge: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """--apply refuses weekday market hours; pin the clock to a Saturday."""

    class _Saturday(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return datetime(2026, 12, 12, 10, 0, 0, tzinfo=tz)

    monkeypatch.setattr(purge, "datetime", _Saturday)


# ---------------------------------------------------------------------------
# Fixture data
# ---------------------------------------------------------------------------

TRADE_SCHEMA = pa.schema([("ticker", pa.string()), ("price", pa.float64())])


def _write(path: Path, rows: list[dict], schema: pa.Schema | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)
    return path


def _trades(root: Path, name: str, tickers: list[str]) -> Path:
    rows = [{"ticker": t, "price": 1.0 + i} for i, t in enumerate(tickers)]
    path = root / "clean" / "option_trades" / f"dt={DAY}" / name
    return _write(path, rows, TRADE_SCHEMA)


def _quote(ticker: str, kind: str, strike: float, close: float, expiry: str = EXPIRY) -> dict:
    return {
        "ticker": ticker,
        "day_close": close,
        "day_last_updated_ns": 1_000,
        "details_contract_type": kind,
        "details_expiration_date": expiry,
        "details_strike_price": strike,
        "underlying_ticker": "I:SPX",
    }


def _snapshot_rows() -> list[dict]:
    """SPX quotes plus SPXO quotes that win parity when nobody filters them.

    Unfiltered, the SPXO pair at 6005 (|C-P| = 0.5) beats the SPXW pair at
    6000 (|C-P| = 1.0), and SPXO alone gives a second expiry a forward.
    """
    return [
        _quote("O:SPXW261218C06000000", "call", 6000.0, 50.0),
        _quote("O:SPXW261218P06000000", "put", 6000.0, 49.0),
        _quote("O:SPXO261218C06005000", "call", 6005.0, 40.0),
        _quote("O:SPXO261218P06005000", "put", 6005.0, 40.5),
        _quote("O:SPXO261224C06010000", "call", 6010.0, 30.0, SPXO_ONLY_EXPIRY),
        _quote("O:SPXO261224P06010000", "put", 6010.0, 31.0, SPXO_ONLY_EXPIRY),
    ]


def _snapshot_pair(root: Path, *, tamper: bool = False) -> tuple[Path, Path]:
    rows = _snapshot_rows()
    snap = _write(
        root / "clean" / "option_snapshots" / f"dt={DAY}"
        / "snapshot_sweep-eod-I:SPX-1000.parquet",
        rows,
    )
    fwd_rows = forward_from_parity(rows)          # what the sweep stored
    if tamper:
        fwd_rows[0]["forward"] += 10.0            # not what parity gives
    fwd = _write(
        root / "clean" / "forwards" / f"dt={DAY}"
        / "snapshot_sweep-eod-I:SPX-1001.parquet",
        fwd_rows,
    )
    return snap, fwd


def _tickers(path: Path) -> list[str]:
    return pq.read_table(path).column("ticker").to_pylist()


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _receipt(root: Path) -> list[dict]:
    files = list((root / "_quarantine" / "foreign-roots").glob("receipt-*.jsonl"))
    assert len(files) == 1, files
    return [json.loads(line) for line in files[0].read_text().splitlines()]


def _main(purge: ModuleType, root: Path, *extra: str) -> int:
    return purge.main(["--data-root", str(root), "--start", DAY, "--end", DAY, *extra])


# ---------------------------------------------------------------------------
# option_trades: clean, mixed, all-foreign and empty files
# ---------------------------------------------------------------------------

def test_clean_file_is_left_alone(purge: ModuleType, tmp_path: Path, saturday: None) -> None:
    f = _trades(tmp_path, "trades_watchlist-SPX-1.parquet",
                ["O:SPXW261218C06000000", "O:SPX261218P06000000"])
    before = f.read_bytes()
    assert _main(purge, tmp_path, "--apply") == 0
    assert f.read_bytes() == before
    assert not list((tmp_path / "_quarantine").rglob("*.parquet"))


def test_empty_file_is_not_treated_as_foreign(purge: ModuleType, tmp_path: Path) -> None:
    """pc.all() of an empty mask is null, not true. The script read that as
    "has foreign rows" and counted every zero-row file as emptied."""
    _trades(tmp_path, "trades_watchlist-SPX-1.parquet", [])
    run = purge.Run(tmp_path, apply=False, receipt=None)
    purge.process_day(run, date.fromisoformat(DAY))
    assert run.stats["option_trades"]["files"] == 0
    assert run.stats["option_trades"]["emptied"] == 0


def test_apply_keeps_an_empty_file_in_clean(
    purge: ModuleType, tmp_path: Path, saturday: None
) -> None:
    """Moving a zero-row file out made the partition look missing."""
    f = _trades(tmp_path, "trades_watchlist-SPX-1.parquet", [])
    assert _main(purge, tmp_path, "--apply") == 0
    assert f.exists()
    assert pq.read_table(f).num_rows == 0
    assert not list((tmp_path / "_quarantine").rglob("*.parquet"))


def test_apply_rewrites_a_mixed_file_under_the_same_name(
    purge: ModuleType, tmp_path: Path, saturday: None
) -> None:
    name = "trades_watchlist-SPX-1795010714703.parquet"
    f = _trades(tmp_path, name, ["O:SPXW261218C06000000", "O:SPXO261218C06005000",
                                 "O:SPX261218P06000000"])
    assert _main(purge, tmp_path, "--apply") == 0

    # Same name in clean/ (readers parse the trailing stamp), foreign rows gone.
    assert f.exists()
    assert _tickers(f) == ["O:SPXW261218C06000000", "O:SPX261218P06000000"]
    assert not list(f.parent.glob(".*purge-tmp"))

    # The original is kept, unchanged, under quarantine.
    q = tmp_path / "_quarantine" / "foreign-roots" / "option_trades" / f"dt={DAY}" / name
    assert q.exists()
    assert len(_tickers(q)) == 3
    assert q.stat().st_ino != f.stat().st_ino   # the swap made a new file

    [rec] = _receipt(tmp_path)
    assert rec["dataset"] == "option_trades"
    assert rec["path"] == str(f)
    assert rec["quarantined"] == str(q)
    assert (rec["rows_before"], rec["rows_after"]) == (3, 2)
    assert rec["dropped"] == {"SPXO2": 1}


def test_apply_moves_an_all_foreign_file_out(
    purge: ModuleType, tmp_path: Path, saturday: None
) -> None:
    name = "trades_watchlist-SPX-2.parquet"
    f = _trades(tmp_path, name, ["O:SPXO261218C06005000", "O:SPXO261218P06005000"])
    assert _main(purge, tmp_path, "--apply") == 0
    assert not f.exists()
    q = tmp_path / "_quarantine" / "foreign-roots" / "option_trades" / f"dt={DAY}" / name
    assert len(_tickers(q)) == 2
    [rec] = _receipt(tmp_path)
    assert (rec["rows_before"], rec["rows_after"]) == (2, 0)


def test_quarantine_never_overwrites_an_earlier_copy(
    purge: ModuleType, tmp_path: Path, saturday: None
) -> None:
    name = "trades_watchlist-SPX-3.parquet"
    qdir = tmp_path / "_quarantine" / "foreign-roots" / "option_trades" / f"dt={DAY}"
    qdir.mkdir(parents=True)
    (qdir / name).write_bytes(b"earlier run")
    _trades(tmp_path, name, ["O:SPXO261218C06005000", "O:SPXW261218C06000000"])
    assert _main(purge, tmp_path, "--apply") == 0
    assert (qdir / name).read_bytes() == b"earlier run"
    assert len(_tickers(qdir / "trades_watchlist-SPX-3.1.parquet")) == 2


# ---------------------------------------------------------------------------
# option_snapshots and the paired forwards file
# ---------------------------------------------------------------------------

def test_forwards_are_recomputed_without_foreign_roots(
    purge: ModuleType, tmp_path: Path, saturday: None, capsys: pytest.CaptureFixture[str]
) -> None:
    snap, fwd = _snapshot_pair(tmp_path)
    assert _main(purge, tmp_path, "--apply") == 0

    assert all("SPXO" not in t for t in _tickers(snap))
    stored = {r["expiration_date"]: r for r in pq.read_table(fwd).to_pylist()}
    # The SPXO-only expiry is removed; the shared one now uses the SPXW pair.
    assert set(stored) == {EXPIRY}
    assert stored[EXPIRY]["atm_strike"] == 6000.0
    assert stored[EXPIRY]["forward"] == pytest.approx(6001.0)

    datasets = sorted(r["dataset"] for r in _receipt(tmp_path))
    assert datasets == ["forwards", "option_snapshots"]
    out = capsys.readouterr().out
    assert "build_surface.py --start 2026-11-18 --end 2026-11-18 --force" in out


def test_unverified_forwards_are_left_untouched(
    purge: ModuleType, tmp_path: Path, saturday: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """If the unfiltered rows do not reproduce the stored file, the recompute
    cannot be trusted, so the forwards file must not change."""
    snap, fwd = _snapshot_pair(tmp_path, tamper=True)
    before = fwd.read_bytes()
    assert _main(purge, tmp_path, "--apply") == 0
    assert fwd.read_bytes() == before
    assert all("SPXO" not in t for t in _tickers(snap))   # the snapshot is still fixed
    assert [r["dataset"] for r in _receipt(tmp_path)] == ["option_snapshots"]
    assert "UNVERIFIED forwards (left untouched): 1" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Dry run and the --apply time gate
# ---------------------------------------------------------------------------

def test_dry_run_is_the_default_and_changes_nothing(
    purge: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _trades(tmp_path, "trades_watchlist-SPX-1.parquet",
            ["O:SPXW261218C06000000", "O:SPXO261218C06005000"])
    _trades(tmp_path, "trades_watchlist-SPX-2.parquet", [])
    _snapshot_pair(tmp_path)
    before = _tree(tmp_path)
    assert _main(purge, tmp_path) == 0
    assert _tree(tmp_path) == before
    assert not (tmp_path / "_quarantine").exists()
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "option_trades     files=    1" in out
    assert "dry run: nothing changed" in out


def test_apply_refuses_weekday_market_hours(
    purge: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Wednesday(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return datetime(2026, 12, 9, 11, 0, 0, tzinfo=tz)

    monkeypatch.setattr(purge, "datetime", _Wednesday)
    f = _trades(tmp_path, "trades_watchlist-SPX-1.parquet", ["O:SPXO261218C06005000"])
    assert _main(purge, tmp_path, "--apply") == 2
    assert f.exists()
