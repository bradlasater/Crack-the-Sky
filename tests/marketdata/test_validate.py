"""Fail-loud validation: foreign roots, mixed underlyings, nulls, empty roots."""

from __future__ import annotations

from datetime import date

import pyarrow as pa

from ingest.schemas import SCHEMAS
from marketdata.validate import FAIL, PASS, main, validate_table, validate_tickers
from tests.marketdata.conftest import (
    partition_path,
    snapshot_row,
    write_records,
)


def test_foreign_roots_fail() -> None:
    checks = validate_tickers(
        ["O:SPY260831C00420000", "O:SPYL260831C00420000"],
        roots=("SPY",),
    )
    purity = next(c for c in checks if c.name == "ticker_purity")
    assert purity.status == FAIL
    assert "SPYL" in purity.detail


def test_spy_only_rejects_spx() -> None:
    """Mixed underlyings in a SPY-only query are a failure."""
    checks = validate_tickers(
        ["O:SPY260831C00420000", "O:SPX260918C07000000"],
        roots=("SPY",),
    )
    purity = next(c for c in checks if c.name == "ticker_purity")
    assert purity.status == FAIL
    assert "SPX" in purity.detail


def test_empty_allowlisted_root_fails() -> None:
    checks = validate_tickers(
        ["O:SPY260831C00420000"],
        roots=("SPY", "SPX", "SPXW"),
    )
    by_name = {c.name: c for c in checks}
    assert by_name["root[SPY]"].status == PASS
    assert by_name["root[SPX]"].status == FAIL
    assert by_name["root[SPXW]"].status == FAIL
    assert "absence is a failure" in by_name["root[SPX]"].detail


def test_required_nulls_fail() -> None:
    schema = SCHEMAS["option_snapshots"]
    rec = snapshot_row("O:SPY260831C00420000")
    rec["ticker"] = None
    table = pa.Table.from_pylist([{f.name: rec.get(f.name) for f in schema}], schema=schema)
    checks = validate_table(table, "option_snapshots", roots=("SPY",))
    req = next(c for c in checks if c.name == "required[ticker]")
    assert req.status == FAIL


def test_decision_log_required_nulls_fail() -> None:
    """A decision row without its rationale or versions is a FAIL, not a gap."""
    from datetime import date as _date

    from ingest.schemas import decision_record

    schema = SCHEMAS["decision_log"]

    def _row() -> dict:
        return decision_record(
            decision_id="bt-0001",
            session_date=_date(2026, 9, 4),
            asof_ns=1,
            src="backtest",
            job="backtest_v0",
            gate="entry",
            rationale="vrp spread above threshold",
            inputs={},
            signals={},
        )

    for col in ("rationale", "versions"):
        rec = _row()
        rec[col] = None
        table = pa.Table.from_pylist(
            [{f.name: rec.get(f.name) for f in schema}], schema=schema
        )
        checks = validate_table(table, "decision_log")
        req = next(c for c in checks if c.name == f"required[{col}]")
        assert req.status == FAIL, col
    assert not any(c.name.startswith("ticker_") for c in checks)


def test_every_vol_features_column_is_required() -> None:
    """Complete or absent: the job writes no row rather than a null, so a
    null anywhere means a malformed write. Pinned to the schema so a new
    column cannot join the dataset without being classified."""
    from marketdata.validate import REQUIRED_NONNULL

    assert REQUIRED_NONNULL["vol_features"] == tuple(
        f.name for f in SCHEMAS["vol_features"])


def test_vol_features_null_fails() -> None:
    schema = SCHEMAS["vol_features"]
    rec = {f.name: None for f in schema} | {
        "date": "2026-09-24", "underlying": "SPXW", "horizon": 5,
        "t_years": 5 / 252, "daycount": "bus/252", "atm_vol": 0.14,
        "atm_fwd_vol": 0.14, "skew": -0.4, "curvature": 1.5, "rv_ann_5": 0.12,
        "rv_ann_22": 0.12, "fc_vol_ann": 0.13, "fc_log_rv_mean": -9.6,
        "fc_log_rv_sd": 0.4, "vrp_var": 0.0027, "vrp_vol": 0.01, "vrp_z": 0.3,
        "on_node": True, "exp_lo": "2026-10-01", "exp_hi": "2026-10-01",
    }
    rec["vrp_z"] = None
    table = pa.Table.from_pylist([rec], schema=schema)
    checks = validate_table(table, "vol_features")
    assert next(c for c in checks if c.name == "required[vrp_z]").status == FAIL
    assert next(c for c in checks if c.name == "required[atm_vol]").status == PASS


def test_empty_table_fails() -> None:
    table = SCHEMAS["option_snapshots"].empty_table()
    checks = validate_table(table, "option_snapshots")
    assert checks[0].status == FAIL
    assert "empty" in checks[0].detail


def test_cli_exit_nonzero_on_foreign_root(tmp_path) -> None:
    dt = date(2026, 8, 28)
    write_records(
        partition_path(tmp_path, "option_snapshots", dt, "snapshot_sweep-SPY-1000.parquet"),
        "option_snapshots",
        [
            snapshot_row("O:SPY260831C00420000"),
            snapshot_row("O:SPYL260831C00420000", underlying="SPYL"),
        ],
    )
    rc = main(
        [
            "--dataset",
            "option_snapshots",
            "--date",
            dt.isoformat(),
            "--roots",
            "SPY",
            "--data-root",
            str(tmp_path),
        ]
    )
    assert rc == 1


def test_cli_ok_on_clean_spy(tmp_path) -> None:
    dt = date(2026, 8, 28)
    write_records(
        partition_path(tmp_path, "option_snapshots", dt, "snapshot_sweep-SPY-1000.parquet"),
        "option_snapshots",
        [snapshot_row("O:SPY260831C00420000")],
    )
    rc = main(
        [
            "--dataset",
            "option_snapshots",
            "--date",
            dt.isoformat(),
            "--roots",
            "SPY",
            "--data-root",
            str(tmp_path),
        ]
    )
    assert rc == 0


def test_cli_bad_date_fails_cleanly(tmp_path) -> None:
    """A malformed --date is a FAIL with exit 1, not a traceback."""
    rc = main(
        [
            "--dataset",
            "option_snapshots",
            "--date",
            "2026-13-40",
            "--data-root",
            str(tmp_path),
        ]
    )
    assert rc == 1


# ---------------------------------------------------------------------------
# --roots narrows the allowlist; it must never extend it
# ---------------------------------------------------------------------------

def test_roots_cannot_admit_a_foreign_root() -> None:
    """`--roots SPYL` would otherwise make SPYL pass the purity check."""
    import pytest

    from marketdata.validate import narrow_roots

    with pytest.raises(ValueError, match="not in the catalog allowlist"):
        narrow_roots(("SPYL",))
    with pytest.raises(ValueError, match="not in the catalog allowlist"):
        narrow_roots(("SPY", "SPXL"))


def test_roots_can_narrow() -> None:
    from marketdata.validate import narrow_roots

    assert narrow_roots(("SPY",)) == ("SPY",)
    assert narrow_roots(("spy", " SPXW ")) == ("SPY", "SPXW")


def test_empty_roots_rejected() -> None:
    import pytest

    from marketdata.validate import narrow_roots

    with pytest.raises(ValueError, match="no roots"):
        narrow_roots(())


def test_malformed_tickers_fail_ticker_parse() -> None:
    """A ticker that is not an OPRA option symbol is counted and FAILs; it is
    neither a foreign root nor silently dropped."""
    checks = validate_tickers(
        ["O:SPY260831C00420000", "SPY", "O:SPY26083C00420000", ""],
        roots=("SPY",),
    )
    by_name = {c.name: c for c in checks}
    assert by_name["ticker_parse"].status == FAIL
    assert by_name["ticker_parse"].detail == "3 ticker(s) are not OPRA option symbols"
    assert by_name["ticker_parse"].data == {"malformed": 3}
    assert by_name["ticker_purity"].status == PASS
    assert by_name["root[SPY]"].status == PASS
    assert "rows" not in by_name


def test_only_malformed_tickers_still_fail_without_a_rows_check() -> None:
    """All-malformed input fails on ticker_parse and the empty root, and does
    not also claim there were no tickers."""
    checks = validate_tickers(["not-a-ticker"], roots=("SPY",))
    by_name = {c.name: c for c in checks}
    assert by_name["ticker_parse"].status == FAIL
    assert by_name["root[SPY]"].status == FAIL
    assert "rows" not in by_name
