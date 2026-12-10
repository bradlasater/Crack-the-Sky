"""Columnar flat-file filtering, local reuse, and exact integer parsing.

The bug that motivated the rewrite: `int(float(v))` on a nanosecond epoch.
Those need ~61 bits and float64 carries a 53-bit mantissa, so the low ~8 bits
were rounded away -- measured at 75% of every landed trade timestamp, off by
up to 128ns. Bar timestamps survived only because they are multiples of 60e9
and so carry 11 trailing zero bits.
"""

from __future__ import annotations

import gzip
from datetime import date
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from ingest import schemas
from ingest.common import landing
from ingest.common.config import Settings
from ingest.common.logging_utils import JsonlLogger
from ingest.jobs.flatfile_pull import (
    CLEAN_DATASET,
    _filter_file,
    _filter_table,
    _int_or_none,
    _pull_dataset,
    reuse_local,
)

TRADES_CSV = (
    "ticker,conditions,correction,exchange,price,sip_timestamp,size\n"
    # a real ns epoch: 61 bits, not representable in float64
    "O:SPY260918C00770000,209,0,312,6.87,1787923996366000000,1\n"
    "O:SPXW260918P07600000,232,0,302,41.5,1787924018759000001,2\n"
    "O:VIX260916C00020000,209,0,312,1.05,1787935542209999999,3\n"
    "O:VIXW260902P00016000,209,0,312,0.90,1787945043350000003,4\n"
    # foreign roots must not survive the filter
    "O:SPXL260918C00250000,209,0,312,1.00,1787945043350000000,5\n"
    "O:VIXY260918C00020000,209,0,312,1.00,1787945043350000000,6\n"
    # empty numerics must become null, not zero
    "O:SPY260918P00700000,,,,,,\n"
)


# ---------------------------------------------------------------------------
# Integer parsing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw",
    ["1787923996366000000", "1787924018759000001", "1787935542209999999",
     "9223372036854775807"],
)
def test_nanosecond_epochs_survive_parsing(raw: str) -> None:
    """int(float(v)) rounded these; int(v) does not."""
    assert _int_or_none(raw) == int(raw)
    assert _int_or_none(raw) != int(float(raw)) or int(float(raw)) == int(raw)


def test_float_round_trip_really_does_corrupt() -> None:
    """Pins why the fix is needed, so nobody 'simplifies' it back."""
    v = "1787923996366000000"
    assert int(float(v)) == 1787923996366000128
    assert _int_or_none(v) == 1787923996366000000


def test_empty_and_none_stay_null() -> None:
    assert _int_or_none("") is None
    assert _int_or_none(None) is None


def test_fractional_strings_still_parse() -> None:
    assert _int_or_none("1.0") == 1


# ---------------------------------------------------------------------------
# Columnar filter == row filter
# ---------------------------------------------------------------------------

def _write_csv(tmp_path: Path, name: str, body: str) -> Path:
    p = tmp_path / name
    with gzip.open(p, "wt", newline="", encoding="utf-8") as fh:
        fh.write(body)
    return p


def test_columnar_and_row_paths_agree(tmp_path: Path) -> None:
    """The rewrite must be a speedup, not a change in output."""
    p = _write_csv(tmp_path, "trades.csv.gz", TRADES_CSV)
    recs, rows_in, rows_kept = _filter_file(p, "trades_v1", None)
    table, rows_in2, rows_kept2 = _filter_table(p, "trades_v1")
    assert (rows_in, rows_kept) == (rows_in2, rows_kept2)

    schema = schemas.SCHEMAS[CLEAN_DATASET["trades_v1"]]
    expected = pa.Table.from_pylist(
        [{f.name: r.get(f.name) for f in schema} for r in recs], schema=schema
    )
    assert expected.equals(table)


def test_filter_keeps_the_allowlist_and_drops_lookalikes(tmp_path: Path) -> None:
    p = _write_csv(tmp_path, "trades.csv.gz", TRADES_CSV)
    table, rows_in, rows_kept = _filter_table(p, "trades_v1")
    assert rows_in == 7
    tickers = table.column("ticker").to_pylist()
    assert rows_kept == len(tickers) == 5
    assert "O:SPXL260918C00250000" not in tickers   # Direxion 3x ETF
    assert "O:VIXY260918C00020000" not in tickers   # ProShares VIX ETF
    assert "O:VIX260916C00020000" in tickers
    assert "O:VIXW260902P00016000" in tickers


def test_timestamps_land_exactly(tmp_path: Path) -> None:
    p = _write_csv(tmp_path, "trades.csv.gz", TRADES_CSV)
    table, _, _ = _filter_table(p, "trades_v1")
    got = table.column("sip_timestamp_ns").to_pylist()
    assert 1787923996366000000 in got
    assert 1787924018759000001 in got   # would round to ...000000
    assert 1787935542209999999 in got   # would round to ...210000000


def test_empty_numerics_become_null_not_zero(tmp_path: Path) -> None:
    p = _write_csv(tmp_path, "trades.csv.gz", TRADES_CSV)
    table, _, _ = _filter_table(p, "trades_v1")
    row = {k: v[-1] for k, v in table.to_pydict().items()}
    assert row["ticker"] == "O:SPY260918P00700000"
    assert row["price"] is None and row["size"] is None
    assert row["sip_timestamp_ns"] is None


def test_columns_absent_from_the_file_are_null(tmp_path: Path) -> None:
    """trades_v1 has no trade_id / participant_timestamp; they must not error."""
    p = _write_csv(tmp_path, "trades.csv.gz", TRADES_CSV)
    table, _, _ = _filter_table(p, "trades_v1")
    assert set(table.column("trade_id").to_pylist()) == {None}
    assert set(table.column("participant_timestamp_ns").to_pylist()) == {None}
    assert set(table.column("src").to_pylist()) == {"flatfile"}


def test_output_matches_the_clean_schema(tmp_path: Path) -> None:
    p = _write_csv(tmp_path, "trades.csv.gz", TRADES_CSV)
    table, _, _ = _filter_table(p, "trades_v1")
    assert table.schema.equals(schemas.SCHEMAS["option_trades"])


# ---------------------------------------------------------------------------
# Local reuse
# ---------------------------------------------------------------------------

def _manifest(tmp_path: Path, dataset: str, day: str, md5: str) -> None:
    import json
    landing.meta_path("flatfile_manifest.json", data_root=tmp_path).write_text(
        json.dumps([{"dataset": dataset, "date": day, "md5": md5,
                     "bytes": 1, "rows_in": 1, "rows_kept": 1}])
    )


def test_reuse_when_the_md5_matches(tmp_path: Path) -> None:
    import hashlib
    from datetime import date

    dest = _write_csv(tmp_path, "x.csv.gz", TRADES_CSV)
    md5 = hashlib.md5(dest.read_bytes()).hexdigest()
    _manifest(tmp_path, "trades_v1", "2026-08-28", md5)
    got = reuse_local(dest, tmp_path, "trades_v1", date(2026, 8, 28))
    assert got is not None and got[1] == md5


def test_refetch_when_the_local_copy_is_wrong(tmp_path: Path) -> None:
    """A truncated or half-written file must not be silently trusted."""
    from datetime import date

    dest = _write_csv(tmp_path, "x.csv.gz", TRADES_CSV)
    _manifest(tmp_path, "trades_v1", "2026-08-28", "0" * 32)
    assert reuse_local(dest, tmp_path, "trades_v1", date(2026, 8, 28)) is None


def test_no_reuse_without_a_manifest_entry(tmp_path: Path) -> None:
    from datetime import date

    dest = _write_csv(tmp_path, "x.csv.gz", TRADES_CSV)
    assert reuse_local(dest, tmp_path, "trades_v1", date(2026, 8, 28)) is None


def test_no_reuse_when_the_file_is_absent(tmp_path: Path) -> None:
    from datetime import date

    _manifest(tmp_path, "trades_v1", "2026-08-28", "0" * 32)
    assert reuse_local(tmp_path / "missing.gz", tmp_path, "trades_v1",
                       date(2026, 8, 28)) is None


# ---------------------------------------------------------------------------
# Replace
# ---------------------------------------------------------------------------

def test_same_millisecond_writes_do_not_overwrite(tmp_path: Path, monkeypatch) -> None:
    """Two writes inside one millisecond must be two files, not one.

    The stamp is millisecond resolution and two back-to-back writes land in
    the same millisecond about half the time, so the second silently
    overwrote the first. Freezing the clock pins the case deterministically
    rather than leaving it to timing.
    """
    from datetime import date

    monkeypatch.setattr(landing, "_epoch_ms", lambda: 1788298047097)
    rows = [{f.name: None for f in schemas.SCHEMAS["option_day_bars"]}]
    paths = [
        landing.write_clean("option_day_bars", date(2026, 8, 28), rows,
                            job="flatfile_pull", data_root=tmp_path)
        for _ in range(2)
    ]
    assert paths[0] != paths[1]
    part = tmp_path / "clean" / "option_day_bars" / "dt=2026-08-28"
    assert len(list(part.glob("*.parquet"))) == 2


def test_collision_keeps_the_parseable_name_shape(tmp_path: Path, monkeypatch) -> None:
    """Readers rsplit on '-' and int() the last token; nudging must preserve that.

    ``coverage_audit._sweep_stamps`` reads sweep times straight out of the
    file name, so a ``-2`` style suffix would be parsed as an underlying and
    the stamp would silently become ``2``.
    """
    from datetime import date

    monkeypatch.setattr(landing, "_epoch_ms", lambda: 1788298047097)
    rows = [{f.name: None for f in schemas.SCHEMAS["option_snapshots"]}]
    for _ in range(2):
        landing.write_clean("option_snapshots", date(2026, 8, 28), rows,
                            job="snapshot_sweep-SPY", data_root=tmp_path)
    part = tmp_path / "clean" / "option_snapshots" / "dt=2026-08-28"
    stamps = []
    for path in part.glob("*.parquet"):
        label, underlying, epoch = path.stem.rsplit("-", 2)
        assert (label, underlying) == ("snapshot_sweep", "SPY")
        stamps.append(int(epoch))
    assert sorted(stamps) == [1788298047097, 1788298047098]


def test_quarantine_prior_moves_not_deletes(tmp_path: Path) -> None:
    """Re-filtering must not leave two files to be double-counted."""
    from datetime import date

    rows = [{f.name: None for f in schemas.SCHEMAS["option_day_bars"]}]
    for _ in range(2):
        landing.write_clean("option_day_bars", date(2026, 8, 28), rows,
                            job="flatfile_pull", data_root=tmp_path)
    part = tmp_path / "clean" / "option_day_bars" / "dt=2026-08-28"
    assert len(list(part.glob("*.parquet"))) == 2

    moved = landing.quarantine_prior("option_day_bars", date(2026, 8, 28),
                                     "flatfile_pull", tmp_path)
    assert len(moved) == 2
    assert not list(part.glob("*.parquet"))
    assert all(m.is_file() for m in moved), "old output must remain recoverable"


def test_quarantine_leaves_other_jobs_alone(tmp_path: Path) -> None:
    """reconcile also writes option_minute_bars; only our own output moves."""
    from datetime import date

    rows = [{f.name: None for f in schemas.SCHEMAS["option_minute_bars"]}]
    landing.write_clean("option_minute_bars", date(2026, 8, 28), rows,
                        job="flatfile_pull", data_root=tmp_path)
    landing.write_clean("option_minute_bars", date(2026, 8, 28), rows,
                        job="reconcile", data_root=tmp_path)
    landing.quarantine_prior("option_minute_bars", date(2026, 8, 28),
                             "flatfile_pull", tmp_path)
    left = [p.name for p in
            (tmp_path / "clean" / "option_minute_bars" / "dt=2026-08-28").glob("*.parquet")]
    assert len(left) == 1 and left[0].startswith("reconcile-")


# ---------------------------------------------------------------------------
# Review follow-ups (PR #15)
# ---------------------------------------------------------------------------

# A decimal-formatted integer alongside a real ns epoch: the row path accepts
# "1.0" via int(float(v)), so the columnar path must too, and it must do it
# without routing the 19-digit timestamp through a float.
DECIMAL_TRADES_CSV = (
    "ticker,conditions,correction,exchange,price,sip_timestamp,size\n"
    "O:SPY260918C00770000,209,0,312,6.87,1787923996366000000,1.0\n"
    "O:SPXW260918P07600000,232,0.0,302,41.5,1787924018759000001,2\n"
)


def test_decimal_formatted_integers_agree_across_paths(tmp_path: Path) -> None:
    """`"1.0"` must not raise in the columnar path where the row path allows it."""
    p = _write_csv(tmp_path, "decimal.csv.gz", DECIMAL_TRADES_CSV)
    recs, _, _ = _filter_file(p, "trades_v1", None)
    table, _, _ = _filter_table(p, "trades_v1")

    schema = schemas.SCHEMAS[CLEAN_DATASET["trades_v1"]]
    expected = pa.Table.from_pylist(
        [{f.name: r.get(f.name) for f in schema} for r in recs], schema=schema
    )
    assert expected.equals(table)
    assert table.column("size").to_pylist() == [1, 2]
    assert table.column("correction").to_pylist() == [0, 0]


def test_decimal_strip_does_not_round_the_timestamp(tmp_path: Path) -> None:
    """The `.0` strip is textual; the 61-bit epoch must survive it exactly."""
    p = _write_csv(tmp_path, "decimal.csv.gz", DECIMAL_TRADES_CSV)
    table, _, _ = _filter_table(p, "trades_v1")
    assert table.column("sip_timestamp_ns").to_pylist() == [
        1787923996366000000, 1787924018759000001
    ]


class _ExplodingS3:
    """Any call means the code reached S3 when it should not have."""

    def head_object(self, **kw: object) -> None:
        raise AssertionError("S3 was contacted during a local refilter")

    def get_object(self, **kw: object) -> None:
        raise AssertionError("S3 was contacted during a local refilter")


def _reusable_day(tmp_path: Path, d: date) -> None:
    """Land a raw csv.gz plus a manifest entry whose md5 matches it."""
    import hashlib

    dest = (tmp_path / "raw" / "flatfiles" / "trades_v1"
            / f"dt={d.isoformat()}" / f"{d.isoformat()}.csv.gz")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(dest, "wt", newline="", encoding="utf-8") as fh:
        fh.write(TRADES_CSV)
    _manifest(tmp_path, "trades_v1", d.isoformat(),
              hashlib.md5(dest.read_bytes()).hexdigest())


def _args(**over: object) -> Any:
    from types import SimpleNamespace

    base: dict[str, Any] = {"dry_run": False, "limit": None,
                            "replace": True, "force_download": False}
    base.update(over)
    return SimpleNamespace(**base)


def _settings_for(tmp_path: Path) -> Settings:
    return Settings(massive_api_key="k", data_root=tmp_path,
                    log_root=tmp_path / "logs")


def test_refilter_does_not_need_s3(tmp_path: Path) -> None:
    """A manifest-verified local file must re-filter with S3 unreachable.

    HEADing first made a purely local rewrite fail whenever credentials had
    expired or the vendor had aged the object out -- reasons that have
    nothing to do with bytes already on disk.
    """
    from datetime import date

    d = date(2026, 8, 28)
    _reusable_day(tmp_path, d)
    result = _pull_dataset(_ExplodingS3(), _settings_for(tmp_path), "trades_v1",
                           d, JsonlLogger(path=None, echo=False), _args())
    assert result.entry is not None and result.entry["rows_kept"] == 5
    part = tmp_path / "clean" / CLEAN_DATASET["trades_v1"] / f"dt={d.isoformat()}"
    assert len(list(part.glob("*.parquet"))) == 1


def test_prior_output_survives_a_failed_write(tmp_path: Path, monkeypatch) -> None:
    """Quarantining before the write would empty the partition when it fails.

    A refilter that dies on a full disk must leave the existing parquet where
    it is, not in _quarantine with nothing written to replace it.
    """
    from datetime import date

    d = date(2026, 8, 28)
    clean = CLEAN_DATASET["trades_v1"]
    _reusable_day(tmp_path, d)

    # Output from an earlier pass, which the failed write must not cost us.
    rows = [{f.name: None for f in schemas.SCHEMAS[clean]}]
    landing.write_clean(clean, d, rows, job="flatfile_pull", data_root=tmp_path)
    part = tmp_path / "clean" / clean / f"dt={d.isoformat()}"
    before = {p.name for p in part.glob("*.parquet")}
    assert len(before) == 1

    def _no_space(*a: object, **k: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(landing, "write_clean_table", _no_space)
    with pytest.raises(OSError):
        _pull_dataset(_ExplodingS3(), _settings_for(tmp_path), "trades_v1", d,
                      JsonlLogger(path=None, echo=False), _args())

    assert {p.name for p in part.glob("*.parquet")} == before
    assert not (tmp_path / "_quarantine").exists()


def test_replace_quarantines_the_old_output_and_keeps_the_new(tmp_path: Path) -> None:
    """The refilter.sh success path: one new file stays, the old one moves.

    The old file is moved, not deleted, so an earlier pass can still be
    recovered from _quarantine/ if the new filter turns out to be wrong.
    """
    import pyarrow.parquet as pq

    d = date(2026, 8, 28)
    clean = CLEAN_DATASET["trades_v1"]
    _reusable_day(tmp_path, d)
    rows = [{f.name: None for f in schemas.SCHEMAS[clean]}]
    old = landing.write_clean(clean, d, rows, job="flatfile_pull", data_root=tmp_path)

    result = _pull_dataset(_ExplodingS3(), _settings_for(tmp_path), "trades_v1", d,
                           JsonlLogger(path=None, echo=False), _args())

    assert result.entry is not None and result.entry["rows_kept"] == 5
    part = tmp_path / "clean" / clean / f"dt={d.isoformat()}"
    left = list(part.glob("*.parquet"))
    assert len(left) == 1 and left[0] != old
    assert pq.ParquetFile(left[0]).metadata.num_rows == 5
    moved = tmp_path / "_quarantine" / "refilter" / clean / f"dt={d.isoformat()}" / old.name
    assert moved.is_file()
    assert pq.ParquetFile(moved).metadata.num_rows == 1


MINUTE_CSV = (
    "ticker,volume,open,close,high,low,window_start,transactions\n"
    "O:SPY260918C00770000,10,6.8,6.9,7.0,6.7,1787923980000000000,3\n"
    "O:SPXW260918P07600000,4,41.0,41.5,42.0,40.5,1787924040000000000,2\n"
    "O:SPXL260918C00250000,1,1.0,1.0,1.0,1.0,1787924040000000000,1\n"
)


def _reusable_minute_day(tmp_path: Path, d: date) -> None:
    """Raw minute_aggs_v1 plus a manifest entry whose md5 matches it."""
    import hashlib

    dest = (tmp_path / "raw" / "flatfiles" / "minute_aggs_v1"
            / f"dt={d.isoformat()}" / f"{d.isoformat()}.csv.gz")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(dest, "wt", newline="", encoding="utf-8") as fh:
        fh.write(MINUTE_CSV)
    _manifest(tmp_path, "minute_aggs_v1", d.isoformat(),
              hashlib.md5(dest.read_bytes()).hexdigest())


def test_replace_after_reconcile_keeps_one_copy_of_minute_bars(tmp_path: Path) -> None:
    """refilter.sh on a day reconcile already rewrote must not double the rows.

    reconcile writes the flat-file minute bars again under its own name
    (``reconcile-*``) and moves flatfile_pull's file aside. ``--replace``
    used to look only for ``flatfile_pull-*``, so it left reconcile's copy
    in place next to its new file, and every row was there twice.
    """
    from types import SimpleNamespace

    import pyarrow.parquet as pq

    from ingest.jobs import reconcile

    d = date(2026, 8, 28)
    clean = CLEAN_DATASET["minute_aggs_v1"]
    part = tmp_path / "clean" / clean / f"dt={d.isoformat()}"
    settings = _settings_for(tmp_path)
    log = JsonlLogger(path=None, echo=False)
    _reusable_minute_day(tmp_path, d)

    first = _pull_dataset(_ExplodingS3(), settings, "minute_aggs_v1", d, log, _args())
    assert first.entry is not None and first.entry["rows_kept"] == 2
    out = reconcile._main(SimpleNamespace(date=d.isoformat(), dry_run=False),
                          settings, log)
    assert out["reconciled"] is True
    assert [p.name.split("-")[0] for p in part.glob("*.parquet")] == ["reconcile"]

    again = _pull_dataset(_ExplodingS3(), settings, "minute_aggs_v1", d, log, _args())
    assert again.entry is not None and again.entry["rows_kept"] == 2

    left = list(part.glob("*.parquet"))
    assert len(left) == 1 and left[0].name.startswith("flatfile_pull-")
    assert sum(pq.ParquetFile(p).metadata.num_rows for p in left) == 2
    # reconcile's copy is kept, only moved aside.
    quarantined = tmp_path / "_quarantine" / "refilter" / clean / f"dt={d.isoformat()}"
    assert any(p.name.startswith("reconcile-") for p in quarantined.glob("*.parquet"))


def test_reconcile_names_match_the_reconcile_job() -> None:
    """flatfile_pull spells these out to avoid a circular import; keep them equal."""
    from ingest.jobs import flatfile_pull, reconcile

    assert flatfile_pull.RECONCILE_JOB == reconcile.JOB
    assert flatfile_pull.RECONCILED_DATASET == reconcile.CLEAN_DATASET


def test_replace_leaves_reconcile_output_in_other_partitions_alone(tmp_path: Path) -> None:
    """Only option_minute_bars holds reconcile output; other datasets are untouched.

    A file named ``reconcile-*`` anywhere else is not a copy of the rows
    being replaced, so it must not be moved.
    """
    d = date(2026, 8, 28)
    clean = CLEAN_DATASET["trades_v1"]
    _reusable_day(tmp_path, d)
    rows = [{f.name: None for f in schemas.SCHEMAS[clean]}]
    other = landing.write_clean(clean, d, rows, job="reconcile", data_root=tmp_path)

    _pull_dataset(_ExplodingS3(), _settings_for(tmp_path), "trades_v1", d,
                  JsonlLogger(path=None, echo=False), _args())
    assert other.is_file()


def test_quarantine_only_moves_the_named_files(tmp_path: Path) -> None:
    """`only` must spare the file just written, and move exactly the rest."""
    from datetime import date

    rows = [{f.name: None for f in schemas.SCHEMAS["option_day_bars"]}]
    old = landing.write_clean("option_day_bars", date(2026, 8, 28), rows,
                              job="flatfile_pull", data_root=tmp_path)
    prior = landing.clean_files("option_day_bars", date(2026, 8, 28),
                                "flatfile_pull", tmp_path)
    new = landing.write_clean("option_day_bars", date(2026, 8, 28), rows,
                              job="flatfile_pull", data_root=tmp_path)

    moved = landing.quarantine_prior("option_day_bars", date(2026, 8, 28),
                                     "flatfile_pull", tmp_path, only=prior)
    assert [m.name for m in moved] == [old.name]
    left = [p.name for p in
            (tmp_path / "clean" / "option_day_bars" / "dt=2026-08-28").glob("*.parquet")]
    assert left == [new.name]
    assert all(m.is_file() for m in moved)


# ---------------------------------------------------------------------------
# Default --date injection
# ---------------------------------------------------------------------------

def test_date_equals_form_is_not_overridden(monkeypatch) -> None:
    """``--date=2026-01-05`` is a single argv token, so a bare
    ``"--date" not in argv`` check misses it -- and since argparse keeps the
    *last* --date, the appended previous-trading-day default silently won over
    the explicit backfill date.
    """
    from ingest.jobs import flatfile_pull as job

    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        job, "run_job", lambda name, fn, argv: seen.setdefault("argv", argv)
    )
    job.main(["--date=2026-01-05"])
    assert seen["argv"] == ["--date=2026-01-05"]


def test_default_date_uses_the_configured_data_root(tmp_path: Path, monkeypatch) -> None:
    """A DATA_ROOT that lives only in .env must decide the T-1 default.

    main() runs before run_job's Settings.load(), so a bare
    previous_trading_day() reads the holiday calendar of /data/massive (or
    whatever the environment says), not the root this box is set up with.
    """
    import json

    from ingest.common import market_gate
    from ingest.jobs import flatfile_pull as job

    data = tmp_path / "data"
    (data / "_meta").mkdir(parents=True)
    # Monday 2026-09-07 is closed in this root's calendar only.
    (data / "_meta" / "holidays.json").write_text(json.dumps([
        {"date": "2026-09-07", "exchange": "NYSE",
         "name": "Labor Day", "status": "closed"}
    ]), encoding="utf-8")
    (tmp_path / ".env").write_text(f"DATA_ROOT={data}\n", encoding="utf-8")
    monkeypatch.delenv("DATA_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(market_gate, "today_et", lambda: date(2026, 9, 8))

    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        job, "run_job", lambda name, fn, argv: seen.setdefault("argv", argv)
    )
    job.main([])
    assert seen["argv"] == ["--date", "2026-09-04"]


def test_default_date_is_injected_when_absent(monkeypatch) -> None:
    from ingest.jobs import flatfile_pull as job

    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        job, "run_job", lambda name, fn, argv: seen.setdefault("argv", argv)
    )
    job.main([])
    assert seen["argv"][0] == "--date"
    date.fromisoformat(seen["argv"][1])
