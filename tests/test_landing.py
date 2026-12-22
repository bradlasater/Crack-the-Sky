"""Landing-zone writer tests: the raw zone is append-only, never rewritten.

The clean writers already nudge their epoch-ms stamp on a same-millisecond
collision (see ``landing._unique_clean_path``); these pin the equivalent
guarantees for the raw writers.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from ingest.common import landing

DT = date(2026, 8, 28)


@pytest.fixture()
def frozen_ms(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the case deterministically rather than leaving it to timing."""
    monkeypatch.setattr(landing, "_epoch_ms", lambda: 1788298047097)


def test_write_raw_appends_on_a_same_millisecond_rerun(
    tmp_path: Path, frozen_ms: None
) -> None:
    """Records land cumulatively: a rerun appends, it does not replace."""
    landing.write_raw("holidays", DT, [{"a": 1}], job="holidays_sync",
                      data_root=tmp_path)
    path = landing.write_raw("holidays", DT, [{"a": 2}], job="holidays_sync",
                             data_root=tmp_path)
    assert path.read_text(encoding="utf-8").splitlines() == ['{"a": 1}', '{"a": 2}']


def test_write_raw_text_never_overwrites(tmp_path: Path, frozen_ms: None) -> None:
    """A whole-document payload cannot be appended to, so the stamp nudges.

    Two same-millisecond writes must both survive -- the raw zone is the
    record of truth and an overwrite would silently lose the first payload.
    """
    first = landing.write_raw_text("flex_executions", DT, "<xml>first</xml>",
                                   job="ibkr_executions", ext="xml",
                                   data_root=tmp_path)
    second = landing.write_raw_text("flex_executions", DT, "<xml>second</xml>",
                                    job="ibkr_executions", ext="xml",
                                    data_root=tmp_path)
    assert first != second
    assert first.read_text(encoding="utf-8") == "<xml>first</xml>"
    assert second.read_text(encoding="utf-8") == "<xml>second</xml>"


def test_write_raw_text_retries_on_a_preclaimed_path(
    tmp_path: Path, frozen_ms: None
) -> None:
    """A path claimed between stamp selection and the open must nudge, not truncate.

    The candidate is claimed with exclusive create ('xb'), so a FileExistsError
    on the first candidate -- here from a file already on disk, standing in for
    a concurrent writer -- retries with the next stamp and leaves the
    pre-existing payload intact.
    """
    out_dir = tmp_path / "raw" / "flex_executions" / f"dt={DT.isoformat()}"
    out_dir.mkdir(parents=True)
    preclaimed = out_dir / "ibkr_executions-1788298047097.xml"
    preclaimed.write_text("<xml>pre-existing</xml>", encoding="utf-8")

    path = landing.write_raw_text("flex_executions", DT, "<xml>new</xml>",
                                  job="ibkr_executions", ext="xml",
                                  data_root=tmp_path)

    assert path == out_dir / "ibkr_executions-1788298047098.xml"
    assert path.read_text(encoding="utf-8") == "<xml>new</xml>"
    assert preclaimed.read_text(encoding="utf-8") == "<xml>pre-existing</xml>"


# ---------------------------------------------------------------------------
# quarantine_prior
# ---------------------------------------------------------------------------

def _land_clean_bytes(root: Path, name: str, payload: bytes) -> Path:
    part = root / "clean" / "option_trades" / f"dt={DT.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    path = part / name
    path.write_bytes(payload)
    return path


def test_quarantine_prior_never_overwrites_a_same_named_file(tmp_path: Path) -> None:
    """Quarantining one partition twice must keep both versions recoverable.

    Path.replace overwrites a same-named target, so the second refilter used
    to silently destroy the first quarantined file -- the data the move
    exists to preserve. The stamp token nudges forward instead, keeping the
    name's shape for the readers that parse it as an integer.
    """
    name = "flatfile_pull-1788298047097.parquet"
    _land_clean_bytes(tmp_path, name, b"first")
    landing.quarantine_prior("option_trades", DT, "flatfile_pull", data_root=tmp_path)
    _land_clean_bytes(tmp_path, name, b"second")
    moved = landing.quarantine_prior("option_trades", DT, "flatfile_pull",
                                     data_root=tmp_path)

    dest = tmp_path / "_quarantine" / "refilter" / "option_trades" / f"dt={DT.isoformat()}"
    assert (dest / name).read_bytes() == b"first"
    assert moved == [dest / "flatfile_pull-1788298047098.parquet"]
    assert moved[0].read_bytes() == b"second"


def test_quarantine_prior_nudges_past_a_run_of_collisions(tmp_path: Path) -> None:
    name = "flatfile_pull-1788298047097.parquet"
    for i in range(3):
        _land_clean_bytes(tmp_path, name, f"v{i}".encode())
        landing.quarantine_prior("option_trades", DT, "flatfile_pull",
                                 data_root=tmp_path)
    dest = tmp_path / "_quarantine" / "refilter" / "option_trades" / f"dt={DT.isoformat()}"
    assert sorted(p.read_bytes() for p in dest.glob("*.parquet")) == [b"v0", b"v1", b"v2"]


def test_quarantine_prior_keeps_the_source_when_the_link_fails(
    tmp_path: Path, monkeypatch
) -> None:
    """The source is unlinked only after its hard link lands.

    Quarantine claims each candidate with os.link so a concurrent move can
    never overwrite a placed file; if the link itself errors (the target fs
    is full, say), the source must stay where a retry can find it rather than
    be half-moved.
    """
    name = "flatfile_pull-1788298047097.parquet"
    src = _land_clean_bytes(tmp_path, name, b"first")

    def fail_link(s, d):
        raise OSError("no space left")

    monkeypatch.setattr(landing.os, "link", fail_link)
    with pytest.raises(OSError):
        landing.quarantine_prior("option_trades", DT, "flatfile_pull",
                                 data_root=tmp_path)
    assert src.is_file() and src.read_bytes() == b"first"


def test_quarantine_prior_retries_after_a_lost_link_race(
    tmp_path: Path, monkeypatch
) -> None:
    """A candidate claimed between selection and link must not lose the file.

    Simulates the TOCTOU race: another process hard-links its own file onto
    the first candidate just as this one tries. The move must fall through to
    the nudged stamp with both versions intact.
    """
    import os

    real_link = os.link
    raced = {"done": False}

    def racing_link(src, dst):
        if not raced["done"]:
            raced["done"] = True
            (tmp_path / "winner").write_bytes(b"winner")
            real_link(tmp_path / "winner", dst)
        return real_link(src, dst)

    name = "flatfile_pull-1788298047097.parquet"
    _land_clean_bytes(tmp_path, name, b"ours")
    monkeypatch.setattr(landing.os, "link", racing_link)
    moved = landing.quarantine_prior("option_trades", DT, "flatfile_pull",
                                     data_root=tmp_path)

    dest = tmp_path / "_quarantine" / "refilter" / "option_trades" / f"dt={DT.isoformat()}"
    assert (dest / name).read_bytes() == b"winner"
    assert moved == [dest / "flatfile_pull-1788298047098.parquet"]
    assert moved[0].read_bytes() == b"ours"


# ---------------------------------------------------------------------------
# replace_clean
# ---------------------------------------------------------------------------

def _dividend(amount: float, ticker: str = "SPY") -> dict:
    return {"ticker": ticker, "dividend_id": f"E{amount}", "cash_amount": amount,
            "ex_dividend_date": "2026-09-18"}


def _part(root: Path, dataset: str = "dividends") -> Path:
    return root / "clean" / dataset / f"dt={DT.isoformat()}"


def _quarantined(root: Path, dataset: str = "dividends") -> list[Path]:
    dest = root / "_quarantine" / "refilter" / dataset / f"dt={DT.isoformat()}"
    return sorted(dest.glob("*.parquet")) if dest.is_dir() else []


def test_replace_clean_leaves_one_file_after_a_rerun(tmp_path: Path) -> None:
    """A second run for the same day replaces the first instead of adding to it.

    ``write_clean`` adds a new file each time, so a whole-partition read of a
    retried day returned every row twice.
    """
    import pyarrow.parquet as pq

    landing.replace_clean("dividends", DT, [_dividend(1.0)], "dividends_sync-SPY",
                          data_root=tmp_path)
    path = landing.replace_clean("dividends", DT, [_dividend(2.0)],
                                 "dividends_sync-SPY", data_root=tmp_path)

    assert sorted(_part(tmp_path).glob("*.parquet")) == [path]
    assert pq.read_table(path).column("cash_amount").to_pylist() == [2.0]
    assert len(_quarantined(tmp_path)) == 1, "the old file must stay recoverable"


def test_replace_clean_leaves_other_jobs_files_alone(tmp_path: Path) -> None:
    """Only this job's own files are replaced, even when the names share a prefix.

    ``clean_files`` matches ``{job}-*.parquet``, so a job named
    ``dividends_sync`` would also match ``dividends_sync-SPY-<ms>.parquet``.
    One ticker's run must never move another ticker's data aside.
    """
    spy = landing.write_clean("dividends", DT, [_dividend(1.0)],
                              job="dividends_sync-SPY", data_root=tmp_path)
    spy_x = landing.write_clean("dividends", DT, [_dividend(3.0, "SPY-X")],
                                job="dividends_sync-SPY-X", data_root=tmp_path)
    other = landing.write_clean("dividends", DT, [_dividend(4.0)],
                                job="backfill", data_root=tmp_path)

    landing.replace_clean("dividends", DT, [_dividend(5.0)], "dividends_sync",
                          data_root=tmp_path)
    landing.replace_clean("dividends", DT, [_dividend(6.0)], "dividends_sync-SPY",
                          data_root=tmp_path)

    left = sorted(_part(tmp_path).glob("*.parquet"))
    assert spy_x in left and other in left
    assert spy not in left
    assert [p.name for p in _quarantined(tmp_path)] == [spy.name]
    assert len(left) == 4  # SPY-X, backfill, and the two replacements


def test_replace_clean_keeps_the_old_file_when_the_write_fails(
    tmp_path: Path, monkeypatch
) -> None:
    """Write first, quarantine second: a failed write must not empty the day."""
    first = landing.replace_clean("dividends", DT, [_dividend(1.0)],
                                  "dividends_sync-SPY", data_root=tmp_path)

    def _boom(*a, **k):
        raise OSError("No space left on device")

    monkeypatch.setattr(landing, "write_clean", _boom)
    with pytest.raises(OSError):
        landing.replace_clean("dividends", DT, [_dividend(2.0)],
                              "dividends_sync-SPY", data_root=tmp_path)
    assert sorted(_part(tmp_path).glob("*.parquet")) == [first]
    assert _quarantined(tmp_path) == []


@pytest.mark.parametrize("writer", ["write_clean", "write_clean_table"])
def test_a_failed_clean_write_leaves_no_parquet_behind(
    tmp_path: Path, monkeypatch, writer: str
) -> None:
    """A crash mid-write must not leave a broken file under a ``*.parquet`` name.

    Readers load every ``*.parquet`` in a partition, so one truncated file
    made every later read of that day raise ``ArrowInvalid``.
    """
    import pyarrow.parquet as pq

    from ingest import schemas

    seen: list[list[Path]] = []

    def _dies_half_way(table, where, *a, **k):
        Path(where).write_bytes(b"PAR1 truncated")
        seen.append(sorted(_part(tmp_path).glob("*.parquet")))
        raise OSError("No space left on device")

    monkeypatch.setattr(pq, "write_table", _dies_half_way)
    records = [_dividend(1.0)]
    with pytest.raises(OSError):
        if writer == "write_clean":
            landing.write_clean("dividends", DT, records, job="dividends_sync-SPY",
                                data_root=tmp_path)
        else:
            table = schemas.pa.Table.from_pylist(
                [{f.name: r.get(f.name) for f in schemas.SCHEMAS["dividends"]}
                 for r in records],
                schema=schemas.SCHEMAS["dividends"],
            )
            landing.write_clean_table("dividends", DT, table,
                                      job="dividends_sync-SPY", data_root=tmp_path)

    assert seen == [[]], "the half-written file must not be visible as *.parquet"
    assert list(_part(tmp_path).iterdir()) == [], "the temporary file is removed"


def test_clean_write_never_overwrites_a_name_claimed_during_the_write(
    tmp_path: Path, monkeypatch, frozen_ms: None
) -> None:
    """The final name is free when it is picked, but the write takes time.

    If another writer lands the same name meanwhile, ``os.replace`` would
    overwrite that file and lose its rows without an error. The name is
    claimed without overwriting, and the stamp moves on, as on other
    same-millisecond collisions.
    """
    import pyarrow.parquet as pq

    real_write = pq.write_table
    part = _part(tmp_path)
    taken = part / "dividends_sync-SPY-1788298047097.parquet"

    def _slow_write(table, where, *a, **k):
        real_write(table, where, *a, **k)
        taken.write_bytes(b"other writer")

    monkeypatch.setattr(pq, "write_table", _slow_write)
    path = landing.write_clean("dividends", DT, [_dividend(1.0)],
                               job="dividends_sync-SPY", data_root=tmp_path)

    assert taken.read_bytes() == b"other writer"
    assert path == part / "dividends_sync-SPY-1788298047098.parquet"
    assert pq.read_table(path).column("cash_amount").to_pylist() == [1.0]
    assert sorted(part.iterdir()) == [taken, path]


def test_clean_write_lands_under_the_final_name(tmp_path: Path) -> None:
    import pyarrow.parquet as pq

    path = landing.write_clean("dividends", DT, [_dividend(1.0)],
                               job="dividends_sync-SPY", data_root=tmp_path)
    assert list(_part(tmp_path).iterdir()) == [path]
    assert path.name.startswith("dividends_sync-SPY-") and path.suffix == ".parquet"
    assert pq.read_table(path).column("cash_amount").to_pylist() == [1.0]


def test_replace_clean_refuses_append_only_datasets(tmp_path: Path) -> None:
    """Refuse before writing, so nothing lands when the move would be refused."""
    from ingest import schemas

    dataset = sorted(schemas.APPEND_ONLY_DATASETS)[0]
    with pytest.raises(ValueError, match="append-only"):
        landing.replace_clean(dataset, DT, [], "backtester", data_root=tmp_path)
    assert not (tmp_path / "clean").exists()
