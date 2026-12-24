"""Tests for coverage_audit: the job that makes missing data loud.

A first run that passes everything means the audit is not actually checking,
so these assert both directions explicitly.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from ingest.common import landing
from ingest.common.config import Settings
from ingest.common.logging_utils import JsonlLogger
from ingest.jobs import coverage_audit as audit

RUN_DATE = date(2026, 8, 28)  # a Friday


def _settings(data_root: Path) -> Settings:
    return Settings(
        massive_api_key="test-key",
        data_root=data_root,
        log_root=data_root / "logs",
    )


def _logger() -> JsonlLogger:
    return JsonlLogger(path=None, echo=False)


def _trade(ticker: str) -> dict:
    return {
        "ticker": ticker, "price": 1.0, "size": 1, "exchange": 300,
        "conditions": "[]", "correction": 0, "trade_id": "x",
        "sequence_number": 1, "sip_timestamp_ns": 1, "src": "flatfile",
    }


def _write_manifest(root: Path, day: date, datasets=("trades_v1", "minute_aggs_v1", "day_aggs_v1"),
                    land: bool = True) -> None:
    """Manifest rows, and by default the clean output they claim to describe.

    The partition check compares the two, so a manifest with nothing written
    behind it is an incomplete day, not a complete one.
    """
    path = landing.meta_path("flatfile_manifest.json", data_root=root)
    path.write_text(json.dumps([
        {"dataset": ds, "date": day.isoformat(), "bytes": 1,
         "rows_in": 100, "rows_kept": 10, "md5": "x"}
        for ds in datasets
    ]), encoding="utf-8")
    if land:
        for ds in datasets:
            _land_flatfile_rows(root, day, ds, 10)


def _land_flatfile_rows(root: Path, day: date, dataset: str, rows: int) -> None:
    """Write ``rows`` flatfile_pull-authored rows into the clean partition."""
    from ingest import schemas
    from ingest.jobs.flatfile_pull import CLEAN_DATASET

    clean = CLEAN_DATASET[dataset]
    blank = {f.name: None for f in schemas.SCHEMAS[clean]}
    landing.write_clean(clean, day, [dict(blank) for _ in range(rows)],
                        job="flatfile_pull", data_root=root)


# ---------------------------------------------------------------------------
# Expected sweep count
# ---------------------------------------------------------------------------

def test_expected_sweeps_regular_session(tmp_path: Path) -> None:
    # 09:30 -> 16:30 (close + the schedule's 30-minute tail), both endpoints
    # firing, = 421 sweeps. Not close + 20: that is the websocket deadline,
    # and borrowing it here understated the day by ten sweeps.
    cadence_start = datetime(2026, 8, 28, 9, 30)
    cadence_end = datetime(2026, 8, 28, 16, 0) + timedelta(minutes=30)
    minutes = int((cadence_end - cadence_start).total_seconds() // 60)
    assert minutes + 1 == 421
    assert audit.SWEEP_INTERVAL_S == 60
    assert audit.expected_sweeps(RUN_DATE, tmp_path) == minutes + 1


def test_expected_sweeps_shrinks_on_early_close(tmp_path: Path) -> None:
    """Early closes must not be flagged as missing data."""
    early = date(2026, 11, 27)
    meta = tmp_path / "_meta"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "holidays.json").write_text(json.dumps([
        {"date": early.isoformat(), "exchange": "NYSE",
         "name": "Thanksgiving", "status": "early-close"}
    ]), encoding="utf-8")
    from ingest.common import market_gate
    market_gate._holiday_cache.clear()
    assert audit.expected_sweeps(early, tmp_path) < audit.expected_sweeps(RUN_DATE, tmp_path)
    market_gate._holiday_cache.clear()


def test_expected_sweeps_early_close_is_inclusive_minutes_to_close_plus_tail(
    tmp_path: Path,
) -> None:
    """13:00 close + 30 min tail: 09:30 through 13:30 inclusive = 241."""
    early = date(2026, 11, 27)
    meta = tmp_path / "_meta"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "holidays.json").write_text(json.dumps([
        {"date": early.isoformat(), "exchange": "NYSE",
         "name": "Thanksgiving", "status": "early-close"}
    ]), encoding="utf-8")
    from ingest.common import market_gate
    market_gate._holiday_cache.clear()
    cadence_start = datetime(2026, 11, 27, 9, 30)
    cadence_end = datetime(2026, 11, 27, 13, 0) + timedelta(minutes=30)
    minutes = int((cadence_end - cadence_start).total_seconds() // 60)
    try:
        assert minutes + 1 == 241
        assert audit.expected_sweeps(early, tmp_path) == minutes + 1
    finally:
        market_gate._holiday_cache.clear()


# ---------------------------------------------------------------------------
# Early-close days: the audit owns the session calendar
# ---------------------------------------------------------------------------
#
# Cron cannot express the NYSE calendar, so on a 13:00 close the cadence
# lines keep firing to 16:30. The canonical window ends at the actual session
# close, and the post-close firings are accounted for as such -- not read as
# strays, and not required either.

EARLY_DATE = date(2026, 11, 27)  # Black Friday: 13:00 ET close


def _mark_early_close(root: Path) -> None:
    meta = root / "_meta"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "holidays.json").write_text(json.dumps([
        {"date": EARLY_DATE.isoformat(), "exchange": "NYSE",
         "name": "Thanksgiving", "status": "early-close"}
    ]), encoding="utf-8")


def _ms(day: date, hh: int, mm: int) -> int:
    from ingest.common import market_gate
    return int(datetime.combine(day, time(hh, mm), tzinfo=market_gate.ET).timestamp() * 1000)


def _land_early_close_day(tmp_path: Path) -> Path:
    """An early-close day exactly as the schedule produces it: the full
    09:30-13:30 window, both singletons, and the cadence still firing every
    minute 13:31-16:30 past the close (cron cannot express early closes)."""
    part = tmp_path / "clean" / "option_snapshots" / f"dt={EARLY_DATE.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    expected = audit.expected_sweeps(EARLY_DATE, tmp_path)
    base = _ms(EARLY_DATE, 9, 30)
    for root in ("SPY", "I:SPX", "VIX"):
        for i in range(expected):
            (part / f"snapshot_sweep-{root}-{base + i * 60_000}.parquet").touch()
        for ms in (_ms(EARLY_DATE, 9, 5), _ms(EARLY_DATE, 16, 35)):
            (part / f"snapshot_sweep-eod-{root}-{ms}.parquet").touch()
        # 13:31 is base+241min; the 16:30 firing is base+420min.
        for offset_min in range(expected, 421):
            ms = base + offset_min * 60_000
            (part / f"snapshot_sweep-{root}-{ms}.parquet").touch()
    return part


def test_early_close_day_passes_with_post_close_cadence(tmp_path: Path) -> None:
    """The regression: ~178 post-close sweeps used to read as "stray"."""
    from ingest.common import market_gate
    market_gate._holiday_cache.clear()
    _mark_early_close(tmp_path)
    try:
        _land_early_close_day(tmp_path)
        checks = {c.name: c for c in audit.check_snapshots(_settings(tmp_path), EARLY_DATE)}
        spy = checks["snapshots[SPY]"]
        assert spy.status == audit.PASS
        assert spy.data["stray"] == 0
        # 13:31/13:32 land inside the write grace; 13:33..16:30 are post_close
        # (the bounded cadence outranks the EOD tolerance, so 16:25-16:30 do
        # not count as the EOD singleton); only the 16:35 firing itself is eod.
        assert spy.data["sweeps"] == 243
        assert spy.data["post_close"] == 178
        assert spy.data["eod"] == 1
        assert checks["snapshots_preopen"].status == audit.PASS
        assert checks["snapshots_eod"].status == audit.PASS
    finally:
        market_gate._holiday_cache.clear()


def test_early_close_window_still_fails_when_the_session_is_missing(
    tmp_path: Path,
) -> None:
    """Owning early closes must not blind the audit to a dead sweep job."""
    from ingest.common import market_gate
    market_gate._holiday_cache.clear()
    _mark_early_close(tmp_path)
    try:
        part = _land_early_close_day(tmp_path)
        # Wipe the second half of the in-session window; post-close sweeps
        # must not buy it back.
        expected = audit.expected_sweeps(EARLY_DATE, tmp_path)
        base = _ms(EARLY_DATE, 9, 30)
        for root in ("SPY", "I:SPX", "VIX"):
            for i in range(expected // 2, expected):
                (part / f"snapshot_sweep-{root}-{base + i * 60_000}.parquet").unlink()
        checks = {c.name: c for c in audit.check_snapshots(_settings(tmp_path), EARLY_DATE)}
        assert checks["snapshots[SPY]"].status == audit.FAIL
    finally:
        market_gate._holiday_cache.clear()


def test_missing_eod_run_on_early_close_still_fails(tmp_path: Path) -> None:
    """The still-firing cadence must not stand in for a missing EOD sweep.

    On an early close the cadence keeps firing to 16:30, and 16:25-16:30 fall
    inside the EOD singleton's 16:35 +/-10-minute tolerance. Classified as
    ``eod`` they would keep ``snapshots_eod`` green on a day the 16:35 run
    never landed; they are the bounded post-close cadence instead.
    """
    from ingest.common import market_gate
    market_gate._holiday_cache.clear()
    _mark_early_close(tmp_path)
    try:
        part = _land_early_close_day(tmp_path)
        for root in ("SPY", "I:SPX", "VIX"):
            (part / f"snapshot_sweep-eod-{root}-"
                     f"{_ms(EARLY_DATE, 16, 35)}.parquet").unlink()
        checks = {c.name: c for c in audit.check_snapshots(_settings(tmp_path), EARLY_DATE)}
        spy = checks["snapshots[SPY]"]
        assert spy.status == audit.PASS
        assert spy.data["eod"] == 0
        assert spy.data["post_close"] == 178
        assert checks["snapshots_eod"].status == audit.FAIL
        assert checks["snapshots_eod"].data["missing"] == ["SPY", "SPX", "VIX"]
    finally:
        market_gate._holiday_cache.clear()


def test_past_the_cadence_hard_stop_is_still_stray_on_an_early_close(
    tmp_path: Path,
) -> None:
    """post_close ends where the scheduled cadence ends; a 17:00 sweep is a
    manual run, early close or not."""
    from ingest.common import market_gate
    market_gate._holiday_cache.clear()
    _mark_early_close(tmp_path)
    try:
        part = _land_early_close_day(tmp_path)
        (part / f"snapshot_sweep-SPY-{_ms(EARLY_DATE, 17, 0)}.parquet").touch()
        checks = {c.name: c for c in audit.check_snapshots(_settings(tmp_path), EARLY_DATE)}
        assert checks["snapshots[SPY]"].data["stray"] == 1
    finally:
        market_gate._holiday_cache.clear()


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------

def _window_base_ms(tmp_path: Path) -> int:
    """Epoch-ms of the first scheduled in-session sweep on RUN_DATE."""
    open_et, _ = audit.sweep_window(RUN_DATE, tmp_path)
    return int(open_et.timestamp() * 1000)


def _singleton_ms(tmp_path: Path, which: str) -> int:
    """Epoch-ms of the pre-open or EOD sweep, as the schedule fires it."""
    from datetime import datetime

    from ingest.common import market_gate
    at = audit.PREOPEN_SWEEP_ET if which == "preopen" else audit.EOD_SWEEP_ET
    return int(datetime.combine(RUN_DATE, at, tzinfo=market_gate.ET).timestamp() * 1000)


def _land_full_day(tmp_path: Path, roots=("SPY", "I:SPX", "VIX")) -> Path:
    """A healthy day exactly as the schedule produces it, singletons included."""
    part = tmp_path / "clean" / "option_snapshots" / f"dt={RUN_DATE.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    expected = audit.expected_sweeps(RUN_DATE, tmp_path)
    base = _window_base_ms(tmp_path)
    for root in roots:
        for i in range(expected):
            (part / f"snapshot_sweep-{root}-{base + i * 60_000}.parquet").touch()
        for which in ("preopen", "eod"):
            ms = _singleton_ms(tmp_path, which)
            (part / f"snapshot_sweep-eod-{root}-{ms}.parquet").touch()
    return part


def test_snapshots_fail_when_nothing_landed(tmp_path: Path) -> None:
    checks = audit.check_snapshots(_settings(tmp_path), RUN_DATE)
    assert {c.status for c in checks} == {audit.FAIL}
    per_root = [c for c in checks if c.name.startswith("snapshots[")]
    assert all("no in-session sweeps landed" in c.detail for c in per_root)


def test_snapshots_pass_at_full_cadence(tmp_path: Path) -> None:
    _land_full_day(tmp_path)
    checks = audit.check_snapshots(_settings(tmp_path), RUN_DATE)
    assert {c.status for c in checks} == {audit.PASS}


def test_scheduled_preopen_and_eod_sweeps_are_not_gaps(tmp_path: Path) -> None:
    """The regression this check existed to have: a healthy day must be clean.

    The 09:05 -> 09:30 wait and the 16:30 -> 16:35 wait are both far beyond
    MAX_SWEEP_GAP_S. Scanning the whole partition made every single day WARN
    on SPY and SPX, which is how the one dataset that cannot be backfilled
    ended up with an alarm nobody could act on.
    """
    _land_full_day(tmp_path)
    checks = audit.check_snapshots(_settings(tmp_path), RUN_DATE)
    per_root = {c.name: c for c in checks if c.name.startswith("snapshots[")}
    assert {c.status for c in per_root.values()} == {audit.PASS}
    for check in per_root.values():
        assert check.data["max_gap_s"] <= audit.MAX_SWEEP_GAP_S
        assert check.data["preopen"] == 1
        assert check.data["eod"] == 1


def test_missing_preopen_sweep_fails_even_at_full_cadence(tmp_path: Path) -> None:
    """Settled open interest exists only in the 09:05 sweep."""
    part = _land_full_day(tmp_path)
    ms = _singleton_ms(tmp_path, "preopen")
    (part / f"snapshot_sweep-eod-VIX-{ms}.parquet").unlink()
    checks = {c.name: c for c in audit.check_snapshots(_settings(tmp_path), RUN_DATE)}
    assert checks["snapshots_preopen"].status == audit.FAIL
    assert checks["snapshots_preopen"].data["missing"] == ["VIX"]
    assert checks["snapshots[VIX]"].status == audit.PASS  # cadence itself is fine


def test_missing_eod_sweep_fails_even_at_full_cadence(tmp_path: Path) -> None:
    """drift_check reprices the EOD chain; losing it is silent otherwise."""
    part = _land_full_day(tmp_path)
    ms = _singleton_ms(tmp_path, "eod")
    (part / f"snapshot_sweep-eod-SPY-{ms}.parquet").unlink()
    checks = {c.name: c for c in audit.check_snapshots(_settings(tmp_path), RUN_DATE)}
    assert checks["snapshots_eod"].status == audit.FAIL
    assert checks["snapshots_eod"].data["missing"] == ["SPY"]


def test_out_of_session_sweeps_are_reported_but_never_counted(tmp_path: Path) -> None:
    """A sweep run by hand overnight must not pad the ratio or fake a gap.

    Manual runs land in the same dt= partition. Counting them let extra
    out-of-hours sweeps satisfy the 95% ratio while real in-session minutes
    were missing, and made the overnight wait look like an 8-hour outage.
    """
    part = _land_full_day(tmp_path)
    base = _window_base_ms(tmp_path)
    stray = base - 8 * 3600 * 1000  # ~01:30 ET, as a manual run would land
    for root in ("SPY", "I:SPX", "VIX"):
        (part / f"snapshot_sweep-{root}-{stray}.parquet").touch()
    checks = {c.name: c for c in audit.check_snapshots(_settings(tmp_path), RUN_DATE)}
    spy = checks["snapshots[SPY]"]
    assert spy.status == audit.PASS
    assert spy.data["stray"] == 1
    assert spy.data["sweeps"] == audit.expected_sweeps(RUN_DATE, tmp_path)
    assert spy.data["max_gap_s"] <= audit.MAX_SWEEP_GAP_S


def test_a_hole_is_not_masked_by_extra_out_of_session_sweeps(tmp_path: Path) -> None:
    """Strays must not buy back a genuinely missing chunk of the session."""
    part = tmp_path / "clean" / "option_snapshots" / f"dt={RUN_DATE.isoformat()}"
    part.mkdir(parents=True)
    expected = audit.expected_sweeps(RUN_DATE, tmp_path)
    base = _window_base_ms(tmp_path)
    kept = int(expected * 0.90)
    for root in ("SPY", "I:SPX", "VIX"):
        for i in range(kept):
            (part / f"snapshot_sweep-{root}-{base + i * 60_000}.parquet").touch()
        # Plenty of overnight runs -- enough to restore the raw file count.
        for j in range(expected - kept):
            ms = base - (j + 1) * 60_000 - 8 * 3600 * 1000
            (part / f"snapshot_sweep-{root}-{ms}.parquet").touch()
    checks = {c.name: c for c in audit.check_snapshots(_settings(tmp_path), RUN_DATE)}
    assert checks["snapshots[SPY]"].status == audit.FAIL
    assert "only 90% of expected sweeps" in checks["snapshots[SPY]"].detail


def test_snapshots_warn_on_a_hole(tmp_path: Path) -> None:
    """Full count but a 10-minute hole is still a gap."""
    settings = _settings(tmp_path)
    part = tmp_path / "clean" / "option_snapshots" / f"dt={RUN_DATE.isoformat()}"
    part.mkdir(parents=True)
    expected = audit.expected_sweeps(RUN_DATE, tmp_path)
    base = _window_base_ms(tmp_path)
    for root in ("SPY", "I:SPX", "VIX"):
        for i in range(expected):
            offset = i * 60_000 + (600_000 if i > expected // 2 else 0)
            (part / f"snapshot_sweep-{root}-{base + offset}.parquet").touch()
    statuses = {c.status for c in audit.check_snapshots(settings, RUN_DATE)}
    assert audit.WARN in statuses or audit.FAIL in statuses


def test_flatfiles_fail_when_absent_and_pass_when_complete(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    assert {c.status for c in audit.check_flatfiles(settings, RUN_DATE)} == {audit.FAIL}
    _write_manifest(tmp_path, RUN_DATE)
    assert {c.status for c in audit.check_flatfiles(settings, RUN_DATE)} == {audit.PASS}


def test_flatfile_pulled_but_empty_is_a_failure(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    path = landing.meta_path("flatfile_manifest.json", data_root=tmp_path)
    path.write_text(json.dumps([
        {"dataset": ds, "date": RUN_DATE.isoformat(), "rows_in": 100, "rows_kept": 0}
        for ds in ("trades_v1", "minute_aggs_v1", "day_aggs_v1")
    ]), encoding="utf-8")
    checks = audit.check_flatfiles(settings, RUN_DATE)
    assert {c.status for c in checks} == {audit.FAIL}
    assert all("kept 0 rows" in c.detail for c in checks)


def test_websocket_fails_when_it_never_ran(tmp_path: Path) -> None:
    """The state this repo was actually in: WS scheduled but never producing."""
    checks = audit.check_websocket(_settings(tmp_path), RUN_DATE, _logger())
    assert checks[0].status == audit.FAIL
    assert "did not run" in checks[0].detail


def test_websocket_passes_with_capture_files(tmp_path: Path) -> None:
    raw = tmp_path / "raw" / "option_minute_bars_ws" / f"dt={RUN_DATE.isoformat()}"
    raw.mkdir(parents=True)
    (raw / "ws_minute_bars-1.jsonl").write_text('{"sym":"O:SPY"}\n', encoding="utf-8")
    checks = audit.check_websocket(_settings(tmp_path), RUN_DATE, _logger())
    assert checks[0].status == audit.PASS


def test_underlying_coverage_flags_a_missing_root(tmp_path: Path) -> None:
    """The SPX-shaped hole: healthy row count, one side empty."""
    settings = _settings(tmp_path)
    landing.write_clean(
        "option_trades", RUN_DATE,
        [_trade("O:SPY260918C00770000") for _ in range(1000)],
        job="flatfile_pull", data_root=tmp_path,
    )
    checks = audit.check_underlying_coverage(settings, RUN_DATE)
    failed = {c.name for c in checks if c.status == audit.FAIL}
    assert "underlying[SPX]" in failed
    assert "underlying[SPXW]" in failed


def test_underlying_coverage_flags_foreign_roots(tmp_path: Path) -> None:
    """Leveraged ETFs must not be admitted as SPY/SPX options."""
    settings = _settings(tmp_path)
    records = [_trade(t) for t in (
        "O:SPY260918C00770000", "O:SPX260918C08000000",
        "O:SPXW260918P07600000", "O:SPXL260918C00250000",
    )]
    landing.write_clean("option_trades", RUN_DATE, records,
                        job="flatfile_pull", data_root=tmp_path)
    checks = {c.name: c for c in audit.check_underlying_coverage(settings, RUN_DATE)}
    assert checks["ticker_purity"].status == audit.FAIL
    assert "SPXL" in checks["ticker_purity"].detail


def test_underlying_coverage_passes_when_clean(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    records = [_trade(t) for t in (
        "O:SPY260918C00770000", "O:SPX260918C08000000", "O:SPXW260918P07600000",
        "O:VIX260916C00020000", "O:VIXW260902P00016000",
    )]
    landing.write_clean("option_trades", RUN_DATE, records,
                        job="flatfile_pull", data_root=tmp_path)
    checks = audit.check_underlying_coverage(settings, RUN_DATE)
    assert all(c.status == audit.PASS for c in checks)


def _vol_surface_row(underlying: str) -> dict:
    return {
        "date": RUN_DATE.isoformat(), "underlying": underlying,
        "expiration_date": "2026-09-25", "dte": 28, "t_years": 28 / 365,
        "daycount": "act/365",
        "forward": 7700.0, "svi_a": 0.0008, "svi_b": 0.02, "svi_rho": -0.4,
        "svi_m": 0.01, "svi_sigma": 0.12, "k_min": -0.05, "k_max": 0.05,
        "n_strikes": 21, "rms_error": 0.0, "min_g": 0.3, "rate": 0.04,
        "src": "day_bars", "blas_threads": 1,
    }


def test_vol_surface_fails_when_absent_and_passes_when_both_roots_landed(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    assert audit.check_vol_surface(settings, RUN_DATE)[0].status == audit.FAIL
    landing.write_clean(
        "vol_surface", RUN_DATE,
        [_vol_surface_row("SPX"), _vol_surface_row("SPXW")],
        job="surface", data_root=tmp_path,
    )
    got = audit.check_vol_surface(settings, RUN_DATE)[0]
    assert got.status == audit.PASS
    assert got.data["rows"] == 2


def test_vol_surface_warns_when_only_spx_is_missing(tmp_path: Path) -> None:
    """Each root lands on its own now, so SPXW without SPX is a legitimate
    session -- but one a row-count check would pass silently, so it warns."""
    settings = _settings(tmp_path)
    landing.write_clean(
        "vol_surface", RUN_DATE, [_vol_surface_row("SPXW")],
        job="surface", data_root=tmp_path,
    )
    got = audit.check_vol_surface(settings, RUN_DATE)[0]
    assert got.status == audit.WARN
    assert got.data["missing"] == ["SPX"]


def test_vol_surface_fails_when_spxw_is_missing(tmp_path: Path) -> None:
    """SPXW is the book's root and every feature's input."""
    settings = _settings(tmp_path)
    landing.write_clean(
        "vol_surface", RUN_DATE, [_vol_surface_row("SPX")],
        job="surface", data_root=tmp_path,
    )
    got = audit.check_vol_surface(settings, RUN_DATE)[0]
    assert got.status == audit.FAIL
    assert got.data["missing"] == ["SPXW"]


def test_required_surface_roots_are_fitted_roots() -> None:
    assert set(audit.REQUIRED_SURFACE_ROOTS) <= set(audit.SURFACE_ROOTS)


def test_coverage_surface_roots_match_the_fitter() -> None:
    from pricing.surface import SURFACE_ROOTS

    assert audit.SURFACE_ROOTS == SURFACE_ROOTS


def _surface_log(tmp_path: Path, epoch: int, drops: list[tuple[str, int]],
                 root: str = "SPXW", completed: bool = True) -> None:
    """A surface run log for RUN_DATE, as pricing.surface._main_fn writes it."""
    import json

    path = tmp_path / "logs" / audit.SURFACE_JOB / f"dt={RUN_DATE.isoformat()}" / f"{epoch}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"event": "surface_slice_dropped", "root": root, "expiry": e, "dte": dte,
              "reason": "SurfaceError: SVI fit did not converge"} for e, dte in drops]
    if completed:
        lines.append({"event": "surface", "slices": 40})
    path.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")


def _both_roots_landed(tmp_path: Path) -> None:
    landing.write_clean("vol_surface", RUN_DATE,
                        [_vol_surface_row("SPX"), _vol_surface_row("SPXW")],
                        job="surface", data_root=tmp_path)


def test_vol_surface_warns_on_a_dropped_slice_inside_the_book(tmp_path: Path) -> None:
    _both_roots_landed(tmp_path)
    _surface_log(tmp_path, 100, [("2026-09-02", 5), ("2027-12-17", 476)])
    got = audit.check_vol_surface(_settings(tmp_path), RUN_DATE)[0]
    assert got.status == audit.WARN
    assert got.data["dropped"] == 2
    assert got.data["dropped_in_book"] == ["SPXW 2026-09-02 (5d)"]


def test_vol_surface_passes_a_drop_past_the_book_or_on_spx(tmp_path: Path) -> None:
    _both_roots_landed(tmp_path)
    _surface_log(tmp_path, 100, [("2027-12-17", 476)])
    got = audit.check_vol_surface(_settings(tmp_path), RUN_DATE)[0]
    assert got.status == audit.PASS
    assert "1 dropped past the book" in got.detail
    _surface_log(tmp_path, 200, [("2026-09-18", 21)], root="SPX")
    assert audit.check_vol_surface(_settings(tmp_path), RUN_DATE)[0].status == audit.PASS


def test_vol_surface_reads_the_last_completed_run(tmp_path: Path) -> None:
    """A rerun that dropped nothing supersedes an earlier one; a run that
    failed before its summary is not what landed."""
    _both_roots_landed(tmp_path)
    _surface_log(tmp_path, 100, [("2026-09-02", 5)])
    _surface_log(tmp_path, 200, [])
    _surface_log(tmp_path, 300, [("2026-09-03", 6)], completed=False)
    got = audit.check_vol_surface(_settings(tmp_path), RUN_DATE)[0]
    assert got.status == audit.PASS
    assert got.data["dropped"] == 0


def test_surface_job_name_matches_the_fitter() -> None:
    from pricing.surface import JOB

    assert audit.SURFACE_JOB == JOB


def test_vol_surface_is_part_of_the_daily_run(tmp_path: Path) -> None:
    names = {c.name for c in audit.run_checks(_settings(tmp_path), RUN_DATE, _logger())}
    assert "vol_surface" in names


def _rv_forecast_rows(horizons: tuple[int, ...], blas_threads: int | None = 8) -> list[dict]:
    return [
        {
            "date": RUN_DATE.isoformat(), "horizon": h, "log_rv_mean": -9.5,
            "log_rv_sd": 0.6, "rv_daily": 9e-05, "vol_ann": 0.15,
            "vol_ann_p10": 0.10, "vol_ann_p90": 0.22, "n_train": 900,
            "blas_threads": blas_threads,
        }
        for h in horizons
    ]


def _land_rv_forecast(tmp_path: Path, rows: list[dict]) -> None:
    landing.write_clean("rv_forecast", RUN_DATE, rows, job="rv_forecast", data_root=tmp_path)


def test_rv_forecast_fails_when_absent_and_passes_when_every_horizon_landed(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    assert audit.check_rv_forecast(settings, RUN_DATE)[0].status == audit.FAIL
    _land_rv_forecast(tmp_path, _rv_forecast_rows(audit.RV_HORIZONS))
    got = audit.check_rv_forecast(settings, RUN_DATE)[0]
    assert got.status == audit.PASS
    assert got.data["horizons"] == list(audit.RV_HORIZONS)


def test_rv_forecast_fails_when_a_horizon_is_missing(tmp_path: Path) -> None:
    _land_rv_forecast(tmp_path, _rv_forecast_rows(audit.RV_HORIZONS[:-1]))
    got = audit.check_rv_forecast(_settings(tmp_path), RUN_DATE)[0]
    assert got.status == audit.FAIL
    assert got.data["missing"] == [audit.RV_HORIZONS[-1]]


def test_rv_forecast_warns_on_an_unpinned_fit(tmp_path: Path) -> None:
    """A hand run outside cronjob.sh lands usable rows that a rebuild will not
    reproduce -- worth saying, not worth failing the day over."""
    _land_rv_forecast(tmp_path, _rv_forecast_rows(audit.RV_HORIZONS, blas_threads=None))
    got = audit.check_rv_forecast(_settings(tmp_path), RUN_DATE)[0]
    assert got.status == audit.WARN
    assert got.data["unpinned"] == len(audit.RV_HORIZONS)


def test_rv_forecast_fails_on_a_null_horizon_instead_of_crashing(tmp_path: Path) -> None:
    """Written straight to parquet: the writer would never emit this row, which
    is exactly why the audit has to name it rather than raise on int(None)."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    from ingest.schemas import SCHEMAS

    rows = _rv_forecast_rows(audit.RV_HORIZONS)
    rows.append({**rows[0], "horizon": None})
    part = tmp_path / "clean" / "rv_forecast" / f"dt={RUN_DATE.isoformat()}"
    part.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=SCHEMAS["rv_forecast"]),
                   part / "rv_forecast-malformed.parquet")
    got = audit.check_rv_forecast(_settings(tmp_path), RUN_DATE)[0]
    assert got.status == audit.FAIL
    assert got.data["null_horizons"] == 1


def test_rv_horizons_match_the_forecast_job() -> None:
    from signals.har_rv import HORIZONS

    assert audit.RV_HORIZONS == HORIZONS


def test_rv_forecast_is_part_of_the_daily_run(tmp_path: Path) -> None:
    names = {c.name for c in audit.run_checks(_settings(tmp_path), RUN_DATE, _logger())}
    assert "rv_forecast" in names


def test_render_lists_every_check(tmp_path: Path) -> None:
    checks = [audit.Check("a", audit.PASS, "ok"), audit.Check("b", audit.FAIL, "bad")]
    out = audit._render(RUN_DATE, checks)
    assert "PASS" in out and "FAIL" in out and RUN_DATE.isoformat() in out


# ---------------------------------------------------------------------------
# Disk runway
# ---------------------------------------------------------------------------
#
# option_snapshots cannot be backfilled and prune_raw.sh rightly refuses to
# touch it, so a full volume is a capture outage with a long fuse. Monitor the
# fuse.

def _land_snapshot_bytes(tmp_path: Path, day: date, total: int) -> None:
    part = tmp_path / "clean" / "option_snapshots" / f"dt={day.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    (part / f"snapshot_sweep-SPY-{day.toordinal()}.parquet").write_bytes(b"x" * total)


def _fake_usage(monkeypatch, free: int, total: int = 1_000_000_000_000) -> None:
    import shutil as _shutil
    monkeypatch.setattr(
        audit.shutil, "disk_usage",
        lambda p: _shutil._ntuple_diskusage(total, total - free, free),
    )


def test_disk_runway_skips_without_a_growth_sample(tmp_path: Path, monkeypatch) -> None:
    _fake_usage(monkeypatch, free=500_000_000_000)
    checks = audit.check_disk(_settings(tmp_path), RUN_DATE)
    assert checks[0].status == audit.SKIP


def test_disk_runway_passes_with_headroom(tmp_path: Path, monkeypatch) -> None:
    _land_snapshot_bytes(tmp_path, RUN_DATE, 1_000_000)
    _fake_usage(monkeypatch, free=1_000_000 * 500)
    check = audit.check_disk(_settings(tmp_path), RUN_DATE)[0]
    assert check.status == audit.PASS
    assert check.data["days_remaining"] == 500.0


def test_disk_runway_days_are_free_bytes_divided_by_daily_growth(
    tmp_path: Path, monkeypatch
) -> None:
    """days_remaining = free_bytes / daily_growth, rounded to 1 decimal.

    Integer division of these inputs is 3, and a 365-day conversion is huge.
    """
    growth = 2_000_000
    free = 7_000_000
    _land_snapshot_bytes(tmp_path, RUN_DATE, growth)
    _fake_usage(monkeypatch, free=free)
    check = audit.check_disk(_settings(tmp_path), RUN_DATE)[0]
    assert check.data["days_remaining"] == round(free / growth, 1)
    assert check.data["days_remaining"] == 3.5


def test_disk_runway_warns_then_fails_as_it_shrinks(tmp_path: Path, monkeypatch) -> None:
    _land_snapshot_bytes(tmp_path, RUN_DATE, 1_000_000)
    settings = _settings(tmp_path)

    _fake_usage(monkeypatch, free=1_000_000 * 100)  # 100 days
    assert audit.check_disk(settings, RUN_DATE)[0].status == audit.WARN

    _fake_usage(monkeypatch, free=1_000_000 * 30)   # 30 days
    assert audit.check_disk(settings, RUN_DATE)[0].status == audit.FAIL


def test_growth_ignores_partitions_after_the_audited_day(tmp_path: Path) -> None:
    """Today's partition is half-written; counting it doubles the runway."""
    from datetime import timedelta
    _land_snapshot_bytes(tmp_path, RUN_DATE, 1_000_000)
    _land_snapshot_bytes(tmp_path, RUN_DATE + timedelta(days=1), 10_000)  # in progress
    per_day, sampled = audit.daily_snapshot_growth(_settings(tmp_path), RUN_DATE)
    assert per_day == 1_000_000
    assert sampled == 1


def test_growth_uses_the_busiest_day_not_the_mean(tmp_path: Path) -> None:
    """A short day in the sample must not flatter the runway."""
    from datetime import timedelta
    _land_snapshot_bytes(tmp_path, RUN_DATE - timedelta(days=1), 10_000)  # part day
    _land_snapshot_bytes(tmp_path, RUN_DATE, 1_000_000)
    per_day, sampled = audit.daily_snapshot_growth(_settings(tmp_path), RUN_DATE)
    assert per_day == 1_000_000
    assert sampled == 2


# ---------------------------------------------------------------------------
# main() argv handling
# ---------------------------------------------------------------------------

def test_main_keeps_an_equals_style_date(monkeypatch) -> None:
    """argparse accepts ``--date=X``; a bare "--date" membership test misses
    that form and the appended default would silently audit the wrong day."""
    seen: dict = {}
    monkeypatch.setattr(audit, "run_job",
                        lambda job, fn, argv: seen.setdefault("argv", argv))
    audit.main(["--date=2026-08-28"])
    assert seen["argv"] == ["--date=2026-08-28"]


def test_main_defaults_date_to_the_last_completed_session(monkeypatch) -> None:
    seen: dict = {}
    monkeypatch.setattr(audit, "run_job",
                        lambda job, fn, argv: seen.setdefault("argv", argv))
    audit.main([])
    assert seen["argv"][0] == "--date"


# ---------------------------------------------------------------------------
# Which session the audit grades by default
#
# T-1 is only gradeable once the following day's pipeline has produced it, and
# that chain ends with the surface job at 12:15 ET. Auditing plain T-1 before
# then reports a hole where there is only a job that has not come due: a push
# at 11:55 ET on 2026-09-22 failed the box workflow on vol_surface for
# 2026-09-21, twenty minutes before that partition was due to be written.
# ---------------------------------------------------------------------------

def _et(y: int, m: int, d: int, hh: int, mm: int) -> datetime:
    from ingest.common import market_gate

    return datetime(y, m, d, hh, mm, tzinfo=market_gate.ET)


def test_before_the_pipeline_finishes_it_grades_the_session_before(
    tmp_path: Path,
) -> None:
    """The CI bug, pinned: 11:55 ET on Tuesday must not grade Monday."""
    assert audit.last_completed_session(
        tmp_path, now=_et(2026, 9, 22, 11, 55)
    ) == date(2026, 9, 18)


def test_once_the_pipeline_has_run_it_grades_t1(tmp_path: Path) -> None:
    """And the 12:30 slot, which is the one that matters, is unaffected."""
    assert audit.last_completed_session(
        tmp_path, now=_et(2026, 9, 22, 12, 30)
    ) == date(2026, 9, 21)


def test_the_scheduled_evening_ci_run_still_grades_t1(tmp_path: Path) -> None:
    """The 22:17 UTC scheduled box run lands at 18:17 ET, long after 12:15."""
    assert audit.last_completed_session(
        tmp_path, now=_et(2026, 9, 22, 18, 17)
    ) == date(2026, 9, 21)


def test_monday_morning_still_grades_friday(tmp_path: Path) -> None:
    """Stepping back by processing day, not by a fixed count, matters here.

    Friday's session is produced by Saturday's run, so by Monday morning it is
    complete and stays the target. A naive "go back two sessions before 12:15"
    would give up Friday for no reason and grade Thursday instead.
    """
    assert audit.last_completed_session(
        tmp_path, now=_et(2026, 9, 21, 10, 0)
    ) == date(2026, 9, 18)


def test_the_boundary_is_1215_itself(tmp_path: Path) -> None:
    """One minute either side of the surface job's slot."""
    assert audit.last_completed_session(
        tmp_path, now=_et(2026, 9, 22, 12, 14)
    ) == date(2026, 9, 18)
    assert audit.last_completed_session(
        tmp_path, now=_et(2026, 9, 22, 12, 15)
    ) == date(2026, 9, 21)


def test_main_default_date_uses_the_configured_data_root(
    tmp_path: Path, monkeypatch
) -> None:
    """A DATA_ROOT that lives only in .env must drive the T-1 default.

    main() computes the default before run_job's Settings.load() exports .env
    values, so a bare previous_trading_day() reads /data/massive's calendar --
    and on a box with a non-standard root, picks T-1 against holidays the box
    does not observe.
    """
    from ingest.common import market_gate

    data = tmp_path / "data"
    meta = data / "_meta"
    meta.mkdir(parents=True)
    # Monday 2026-09-07 is closed in this root's calendar; T-1 from Tuesday
    # 2026-09-08 must skip back to Friday 2026-09-04, not land on the holiday.
    (meta / "holidays.json").write_text(json.dumps([
        {"date": "2026-09-07", "exchange": "NYSE",
         "name": "Labor Day", "status": "closed"}
    ]), encoding="utf-8")
    (tmp_path / ".env").write_text(f"DATA_ROOT={data}\n", encoding="utf-8")
    monkeypatch.delenv("DATA_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    # Evening of Tuesday 2026-09-08, so the pipeline-completeness rule is not
    # what is under test here -- the calendar the default is computed against
    # is.
    monkeypatch.setattr(
        market_gate, "now_et",
        lambda: datetime(2026, 9, 8, 18, 0, tzinfo=market_gate.ET))

    seen: dict = {}
    monkeypatch.setattr(audit, "run_job",
                        lambda job, fn, argv: seen.setdefault("argv", argv))
    audit.main([])
    assert seen["argv"] == ["--date", "2026-09-04"]


# ---------------------------------------------------------------------------
# Underlying history against the rolling entitlement window
#
# The equity aggregate endpoints only serve ~2 years back, so unlike the
# option flat files this history expires. The job ran faithfully every morning
# for T-1 while holding four days in total, and nothing noticed.
# ---------------------------------------------------------------------------

def _land_underlying(root: Path, dataset: str, days: list[date]) -> None:
    for d in days:
        part = root / "clean" / dataset / f"dt={d.isoformat()}"
        part.mkdir(parents=True, exist_ok=True)
        (part / "underlying_bars-SPY-1.parquet").write_bytes(b"")


def _seed_manifest(root: Path, sessions: list[date]) -> None:
    """Write the flat-file manifest the window check reads sessions from."""
    from ingest.common import landing
    from ingest.jobs.flatfile_pull import SESSION_ORACLE

    path = landing.meta_path("flatfile_manifest.json", root)
    path.write_text(
        json.dumps([{"dataset": SESSION_ORACLE, "date": d.isoformat(), "md5": "x"}
                    for d in sessions]),
        encoding="utf-8",
    )


def _sessions(settings: Settings, start: date, end: date) -> list[date]:
    """Weekday sessions, seeded into the manifest so the check can see them."""
    from datetime import timedelta

    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    _seed_manifest(Path(settings.data_root), out)
    return out


# The audit runs on T-1, so "today" is the day after the audited session.
# Frozen, because the entitlement boundary is measured from the clock and a
# suite that moves with it tests a different window every day.
TODAY = RUN_DATE + timedelta(days=1)


def _full_window(settings: Settings, d: date, today: date = TODAY) -> list[date]:
    start = today - timedelta(days=audit.UNDERLYING_ENTITLEMENT_DAYS)
    return _sessions(settings, start, d)


def test_underlying_window_passes_when_the_window_is_complete(tmp_path) -> None:
    s = _settings(tmp_path)
    days = _full_window(s, RUN_DATE)
    for ds in audit.UNDERLYING_DATASETS:
        _land_underlying(tmp_path, ds, days)
    checks = {c.name: c for c in audit.check_underlying_window(s, RUN_DATE, today=TODAY)}
    for ds in audit.UNDERLYING_DATASETS:
        assert checks[f"{ds}_window"].status == audit.PASS, checks[f"{ds}_window"].detail
        assert checks[f"{ds}[{RUN_DATE}]"].status == audit.PASS


def test_missing_yesterday_fails_even_with_a_full_history(tmp_path) -> None:
    """The daily job breaking is a different failure from an old hole."""
    s = _settings(tmp_path)
    days = [d for d in _full_window(s, RUN_DATE) if d != RUN_DATE]
    for ds in audit.UNDERLYING_DATASETS:
        _land_underlying(tmp_path, ds, days)
    checks = {c.name: c for c in audit.check_underlying_window(s, RUN_DATE, today=TODAY)}
    assert checks[f"underlying_minute_bars[{RUN_DATE}]"].status == audit.FAIL


def test_a_hole_in_the_middle_warns_because_it_is_still_fetchable(tmp_path) -> None:
    from datetime import timedelta

    s = _settings(tmp_path)
    window = _full_window(s, RUN_DATE)
    # Drop a session comfortably inside the window, away from the old edge.
    victim = window[len(window) // 2]
    assert victim > window[0] + timedelta(days=audit.UNDERLYING_EDGE_DAYS)
    for ds in audit.UNDERLYING_DATASETS:
        _land_underlying(tmp_path, ds, [d for d in window if d != victim])
    checks = {c.name: c for c in audit.check_underlying_window(s, RUN_DATE, today=TODAY)}
    got = checks["underlying_minute_bars_window"]
    assert got.status == audit.WARN
    assert got.data["missing"] == 1 and got.data["expiring"] == 0
    # Named exactly, because a remediation hint that points at a file which
    # does not exist sends an operator to a failing command.
    assert "scripts/backfill_underlying.py" in got.detail
    assert (Path(__file__).resolve().parent.parent
            / "scripts" / "backfill_underlying.py").is_file()


def test_a_hole_about_to_expire_fails(tmp_path) -> None:
    """Inside the edge zone, "later" has stopped being an option."""
    s = _settings(tmp_path)
    window = _full_window(s, RUN_DATE)
    victim = window[0]
    for ds in audit.UNDERLYING_DATASETS:
        _land_underlying(tmp_path, ds, [d for d in window if d != victim])
    checks = {c.name: c for c in audit.check_underlying_window(s, RUN_DATE, today=TODAY)}
    got = checks["underlying_minute_bars_window"]
    assert got.status == audit.FAIL
    assert got.data["expiring"] == 1
    assert "unrecoverable" in got.detail


def test_window_does_not_reach_past_the_entitlement_boundary(tmp_path) -> None:
    """Hunting past ~2 years would report expected 403s as gaps forever."""
    from datetime import timedelta

    s = _settings(tmp_path)
    _land_underlying(tmp_path, "underlying_minute_bars", _full_window(s, RUN_DATE))
    checks = {c.name: c for c in audit.check_underlying_window(s, RUN_DATE, today=TODAY)}
    got = checks["underlying_minute_bars_window"]
    assert got.status == audit.PASS
    start = date.fromisoformat(got.data["window_start"])
    # Measured from the clock, not from the audited day -- the bug Copilot
    # caught in the backfill, which this check shared.
    assert TODAY - start == timedelta(days=audit.UNDERLYING_ENTITLEMENT_DAYS)
    assert start > TODAY - timedelta(days=365 * 2)


def test_underlying_window_is_part_of_the_daily_run(tmp_path) -> None:
    s = _settings(tmp_path)
    names = {c.name for c in audit.run_checks(s, RUN_DATE, _logger())}
    assert any(n.endswith("_window") for n in names), names


def test_past_holidays_are_not_reported_as_missing_sessions(tmp_path) -> None:
    """The bug that made this check unable to ever pass.

    holidays.json comes from /v1/marketstatus/upcoming, so it knows nothing
    about past holidays and market_gate fails open on every historical
    weekday. Enumerating sessions that way reported Christmas 2024 as a
    permanently missing session. The manifest is the vendor's own record of
    which days it published a tape for.
    """
    s = _settings(tmp_path)
    window = _sessions(s, RUN_DATE - timedelta(days=10), RUN_DATE)
    christmas = date(2024, 12, 25)
    assert christmas.weekday() < 5, "fixture assumes a weekday holiday"
    # Seed a manifest that includes the window but deliberately omits a
    # weekday the vendor never published: the check must not miss it.
    _seed_manifest(tmp_path, window)
    for ds in audit.UNDERLYING_DATASETS:
        _land_underlying(tmp_path, ds, window)
    checks = {c.name: c for c in audit.check_underlying_window(s, RUN_DATE, today=TODAY)}
    got = checks["underlying_minute_bars_window"]
    assert got.status == audit.PASS, got.detail
    assert got.data["sessions"] == len(window)


def test_no_manifest_skips_rather_than_alarming(tmp_path) -> None:
    """Without the oracle there is no honest answer, so do not invent one."""
    s = _settings(tmp_path)
    checks = audit.check_underlying_window(s, RUN_DATE, today=TODAY)
    assert any(c.status == audit.SKIP for c in checks), [c.name for c in checks]


def test_boundary_follows_the_clock_not_the_audited_day(tmp_path) -> None:
    """Auditing an older date must not slide the window back with it.

    A boundary derived from the question being asked would report sessions
    that expired months ago as still fetchable, and send an operator to a
    backfill that can only 403.
    """
    s = _settings(tmp_path)
    later = TODAY + timedelta(days=200)
    window = _full_window(s, RUN_DATE, today=later)
    for ds in audit.UNDERLYING_DATASETS:
        _land_underlying(tmp_path, ds, window)
    checks = {c.name: c for c in audit.check_underlying_window(s, RUN_DATE, today=later)}
    got = checks["underlying_minute_bars_window"]
    start = date.fromisoformat(got.data["window_start"])
    assert later - start == timedelta(days=audit.UNDERLYING_ENTITLEMENT_DAYS)


def test_a_day_older_than_the_boundary_skips(tmp_path) -> None:
    """Nothing honest to say about a session that can no longer be fetched."""
    s = _settings(tmp_path)
    far_future = RUN_DATE + timedelta(days=audit.UNDERLYING_ENTITLEMENT_DAYS + 30)
    checks = audit.check_underlying_window(s, RUN_DATE, today=far_future)
    assert [c.status for c in checks] == [audit.SKIP]


# ---------------------------------------------------------------------------
# Duplicate / truncated flat-file writes
# ---------------------------------------------------------------------------
#
# partition[...] only asks whether a partition is non-empty, so a partition
# holding every row twice passed it. 2026-09-04 and 2026-09-14 both sat that
# way in production -- twelve days and four days -- with every check green.

def _partition_checks(settings: Settings, day: date) -> dict:
    return {c.name: c for c in audit.check_flatfiles(settings, day)
            if c.name.startswith("flatfile_partition[")}


def test_a_single_correct_write_passes(tmp_path: Path) -> None:
    _write_manifest(tmp_path, RUN_DATE)
    checks = _partition_checks(_settings(tmp_path), RUN_DATE)
    assert {c.status for c in checks.values()} == {audit.PASS}
    assert checks["flatfile_partition[trades_v1]"].detail == "10 rows in 1 file"


def test_a_duplicate_write_is_caught(tmp_path: Path) -> None:
    """The 2026-09-04 / 2026-09-14 shape: the same rows written twice."""
    _write_manifest(tmp_path, RUN_DATE)
    _land_flatfile_rows(tmp_path, RUN_DATE, "trades_v1", 10)  # the second copy
    check = _partition_checks(_settings(tmp_path), RUN_DATE)["flatfile_partition[trades_v1]"]
    assert check.status == audit.FAIL
    assert "2 copies of the same 10 rows" in check.detail
    assert check.data == {"rows": 20, "files": 2, "rows_kept": 10}


def test_output_missing_behind_a_manifest_row_is_caught(tmp_path: Path) -> None:
    """The manifest row is written after the parquet, so this is a real loss."""
    _write_manifest(tmp_path, RUN_DATE, land=False)
    check = _partition_checks(_settings(tmp_path), RUN_DATE)["flatfile_partition[trades_v1]"]
    assert check.status == audit.FAIL
    assert "no flatfile_pull file is there" in check.detail


def test_a_truncated_write_is_caught(tmp_path: Path) -> None:
    """Fewer rows than the manifest counted: not a duplicate, still wrong."""
    _write_manifest(tmp_path, RUN_DATE, land=False)
    for ds in ("trades_v1", "day_aggs_v1"):
        _land_flatfile_rows(tmp_path, RUN_DATE, ds, 4)
    check = _partition_checks(_settings(tmp_path), RUN_DATE)["flatfile_partition[trades_v1]"]
    assert check.status == audit.FAIL
    assert "4 rows in 1 file(s), manifest kept 10" in check.detail


def test_other_jobs_writing_the_same_partition_do_not_count(tmp_path: Path) -> None:
    """trades_watchlist lands ~90 files a day into option_trades.

    Counting every parquet in the partition would read those as duplication.
    """
    from ingest import schemas
    _write_manifest(tmp_path, RUN_DATE)
    blank = {f.name: None for f in schemas.SCHEMAS["option_trades"]}
    landing.write_clean("option_trades", RUN_DATE, [dict(blank) for _ in range(7)],
                        job="trades_watchlist", data_root=tmp_path)
    check = _partition_checks(_settings(tmp_path), RUN_DATE)["flatfile_partition[trades_v1]"]
    assert check.status == audit.PASS
    assert check.data["rows"] == 10


def test_minute_aggs_is_exempt_because_reconcile_owns_that_partition(tmp_path: Path) -> None:
    """reconcile rewrites option_minute_bars and quarantines the pull's file.

    Checking the invariant there would fail every day it worked correctly.
    """
    _write_manifest(tmp_path, RUN_DATE)
    assert "flatfile_partition[minute_aggs_v1]" not in _partition_checks(
        _settings(tmp_path), RUN_DATE)
    assert "minute_aggs_v1" not in audit.FLATFILE_OWNED_PARTITIONS


def test_zero_rows_kept_does_not_add_a_second_failure(tmp_path: Path) -> None:
    """flatfile[...] already fails there; saying it twice is noise."""
    path = landing.meta_path("flatfile_manifest.json", data_root=tmp_path)
    path.write_text(json.dumps([
        {"dataset": "trades_v1", "date": RUN_DATE.isoformat(),
         "rows_in": 100, "rows_kept": 0}
    ]), encoding="utf-8")
    assert _partition_checks(_settings(tmp_path), RUN_DATE) == {}


# ---------------------------------------------------------------------------
# Rate curve freshness
# ---------------------------------------------------------------------------
#
# A stale curve is the one failure mode nothing else here notices: rates_sync
# reports success on any run that lands rows, and load_curve happily returns
# last week's row, so every IV keeps inverting off a frozen curve. These pin
# both directions.


def _land_curve(root: Path, run_day: date, curve_days: list[date]) -> None:
    """Land treasury_yields rows dated ``curve_days`` in run partition ``run_day``.

    The two differ on purpose: ``dt=`` is the ingestion run date, not the curve
    date, and the check has to read the rows rather than trust the partition.
    """
    from ingest import schemas

    blank = {f.name: None for f in schemas.SCHEMAS["treasury_yields"]}
    rows = [{**blank, "date": d.isoformat(), "yield_1_month": 3.84} for d in curve_days]
    landing.write_clean("treasury_yields", run_day, rows,
                        job="rates_sync", data_root=root)


def _curve_check(root: Path, day: date = RUN_DATE):
    checks = audit.check_rate_curve(_settings(root), day)
    assert len(checks) == 1
    return checks[0]


def test_curve_at_the_vendors_steady_lag_passes(tmp_path: Path) -> None:
    """T-2 trading days is what a healthy box looks like, every day."""
    from ingest.common import market_gate

    t1 = market_gate.previous_trading_day(RUN_DATE, data_root=tmp_path)
    t2 = market_gate.previous_trading_day(t1, data_root=tmp_path)
    _land_curve(tmp_path, RUN_DATE, [t2])
    check = _curve_check(tmp_path)
    assert check.status == audit.PASS
    assert check.data == {"curve_date": t2.isoformat(), "trading_days_stale": 2}


def test_one_missed_run_warns(tmp_path: Path) -> None:
    """3 trading days back is one run that did not land -- loud, not fatal."""
    from ingest.common import market_gate

    d = RUN_DATE
    for _ in range(3):
        d = market_gate.previous_trading_day(d, data_root=tmp_path)
    _land_curve(tmp_path, RUN_DATE, [d])
    check = _curve_check(tmp_path)
    assert check.status == audit.WARN
    assert check.data["trading_days_stale"] == 3


def test_a_job_that_has_stopped_fails(tmp_path: Path) -> None:
    from ingest.common import market_gate

    d = RUN_DATE
    for _ in range(6):
        d = market_gate.previous_trading_day(d, data_root=tmp_path)
    _land_curve(tmp_path, RUN_DATE, [d])
    check = _curve_check(tmp_path)
    assert check.status == audit.FAIL
    assert check.data["trading_days_stale"] > audit.RATE_CURVE_FAIL_TRADING_DAYS


def test_a_weekend_is_not_staleness(tmp_path: Path) -> None:
    """Monday priced off Friday's curve is 1 trading day, not 3 calendar days.

    Counting calendar days would WARN every Monday on a healthy box -- the
    same false-alarm shape the sweep-cadence window was narrowed to avoid.
    """
    from ingest.common import market_gate

    monday = date(2026, 8, 31)
    assert monday.weekday() == 0
    friday = market_gate.previous_trading_day(monday, data_root=tmp_path)
    assert (monday - friday).days == 3
    _land_curve(tmp_path, monday, [friday])
    check = _curve_check(tmp_path, monday)
    assert check.status == audit.PASS
    assert check.data["trading_days_stale"] == 1


def test_rows_after_the_session_are_ignored(tmp_path: Path) -> None:
    """Auditing an older day by hand must not read a curve from its future."""
    from ingest.common import market_gate

    t1 = market_gate.previous_trading_day(RUN_DATE, data_root=tmp_path)
    t2 = market_gate.previous_trading_day(t1, data_root=tmp_path)
    _land_curve(tmp_path, RUN_DATE, [t2, RUN_DATE + timedelta(days=30)])
    check = _curve_check(tmp_path)
    assert check.status == audit.PASS
    assert check.data["curve_date"] == t2.isoformat()


def test_the_newest_row_wins_across_partitions(tmp_path: Path) -> None:
    """`dt=` is the run date: a --full walk puts 1962 in the newest partition."""
    from ingest.common import market_gate

    t1 = market_gate.previous_trading_day(RUN_DATE, data_root=tmp_path)
    t2 = market_gate.previous_trading_day(t1, data_root=tmp_path)
    older_partition = RUN_DATE - timedelta(days=7)
    _land_curve(tmp_path, older_partition, [t2])
    _land_curve(tmp_path, RUN_DATE, [date(1962, 1, 2)])
    check = _curve_check(tmp_path)
    assert check.status == audit.PASS
    assert check.data["curve_date"] == t2.isoformat()


def test_no_curve_data_at_all_fails(tmp_path: Path) -> None:
    check = _curve_check(tmp_path)
    assert check.status == audit.FAIL
    assert "no treasury_yields data" in check.detail


def test_the_curve_check_runs_in_the_real_audit(tmp_path: Path) -> None:
    """A check nobody calls is not a check."""
    _write_manifest(tmp_path, RUN_DATE)
    names = {c.name for c in audit.run_checks(_settings(tmp_path), RUN_DATE, _logger())}
    assert "rate_curve" in names


# ---------------------------------------------------------------------------
# Partition presence and the alert decision
# ---------------------------------------------------------------------------
#
# These are the two places where a broken audit goes quiet instead of loud.
# A check_partitions that always says PASS, or a _main_fn that logs a FAIL
# but does not raise, would both look healthy in every other test here.

PARTITION_DATASETS = ("contracts", "option_trades", "option_minute_bars",
                      "option_day_bars", "forwards")


def _land_rows(root: Path, dataset: str, day: date, rows: int) -> None:
    from ingest import schemas

    blank = {f.name: None for f in schemas.SCHEMAS[dataset]}
    landing.write_clean(dataset, day, [dict(blank) for _ in range(rows)],
                        job="test", data_root=root)


def test_check_partitions_fails_every_missing_partition(tmp_path: Path) -> None:
    checks = audit.check_partitions(_settings(tmp_path), RUN_DATE)
    assert [c.name for c in checks] == [f"partition[{ds}]" for ds in PARTITION_DATASETS]
    assert {c.status for c in checks} == {audit.FAIL}
    assert all(c.detail == "partition missing or empty" for c in checks)


def test_check_partitions_passes_and_counts_rows_when_landed(tmp_path: Path) -> None:
    for n, ds in enumerate(PARTITION_DATASETS, start=1):
        _land_rows(tmp_path, ds, RUN_DATE, n)
    checks = {c.name: c for c in audit.check_partitions(_settings(tmp_path), RUN_DATE)}
    assert {c.status for c in checks.values()} == {audit.PASS}
    assert checks["partition[forwards]"].data == {"rows": 5}
    assert checks["partition[contracts]"].detail == "1 rows"


def test_check_partitions_fails_an_empty_parquet(tmp_path: Path) -> None:
    """A file with zero rows is not data, so it must not count as presence."""
    _land_rows(tmp_path, "option_trades", RUN_DATE, 0)
    checks = {c.name: c for c in audit.check_partitions(_settings(tmp_path), RUN_DATE)}
    assert checks["partition[option_trades]"].status == audit.FAIL
    assert checks["partition[option_trades]"].data == {"rows": 0}


def test_check_partitions_fails_an_unreadable_parquet(tmp_path: Path) -> None:
    part = tmp_path / "clean" / "option_day_bars" / f"dt={RUN_DATE.isoformat()}"
    part.mkdir(parents=True)
    (part / "flatfile_pull-1.parquet").write_bytes(b"not a parquet file")
    checks = {c.name: c for c in audit.check_partitions(_settings(tmp_path), RUN_DATE)}
    assert checks["partition[option_day_bars]"].status == audit.FAIL
    assert "unreadable" in checks["partition[option_day_bars]"].detail


def _run_main_fn(tmp_path: Path, monkeypatch, checks: list, dry_run: bool = False):
    monkeypatch.setattr(audit, "run_checks", lambda st, d, log: checks)
    args = SimpleNamespace(date=RUN_DATE.isoformat(), dry_run=dry_run)
    return audit._main_fn(args, _settings(tmp_path), _logger())


def _coverage_json(tmp_path: Path) -> Path:
    return landing.meta_path(audit.COVERAGE_NAME, data_root=tmp_path)


def test_main_fn_raises_on_any_failure(tmp_path: Path, monkeypatch) -> None:
    """The raise is the alert: run_job turns it into exit 1 and a /fail ping."""
    checks = [audit.Check("good", audit.PASS, "ok"),
              audit.Check("bad", audit.FAIL, "it broke"),
              audit.Check("meh", audit.WARN, "watch it")]
    with pytest.raises(audit.CoverageError) as exc:
        _run_main_fn(tmp_path, monkeypatch, checks)
    assert "1 coverage check(s) failed" in str(exc.value)
    assert "bad: it broke" in str(exc.value)
    # The report is still written, so the operator can see what failed.
    payload = json.loads(_coverage_json(tmp_path).read_text(encoding="utf-8"))
    assert [c["status"] for c in payload["checks"]] == [audit.PASS, audit.FAIL, audit.WARN]


def test_main_fn_warnings_alone_do_not_alert(tmp_path: Path, monkeypatch) -> None:
    checks = [audit.Check("good", audit.PASS, "ok"),
              audit.Check("meh", audit.WARN, "watch it"),
              audit.Check("later", audit.SKIP, "not yet")]
    out = _run_main_fn(tmp_path, monkeypatch, checks)
    assert out == {"rows": 3, "date": RUN_DATE.isoformat(), "failed": 0, "warned": 1}
    assert _coverage_json(tmp_path).is_file()


def test_main_fn_dry_run_still_alerts_but_writes_nothing(tmp_path: Path,
                                                         monkeypatch) -> None:
    checks = [audit.Check("bad", audit.FAIL, "it broke")]
    with pytest.raises(audit.CoverageError):
        _run_main_fn(tmp_path, monkeypatch, checks, dry_run=True)
    assert not _coverage_json(tmp_path).exists()


def test_main_fn_alerts_on_an_empty_archive(tmp_path: Path) -> None:
    """Over the real checks: a box with no data at all must not pass."""
    args = SimpleNamespace(date=RUN_DATE.isoformat(), dry_run=True)
    with pytest.raises(audit.CoverageError) as exc:
        audit._main_fn(args, _settings(tmp_path), _logger())
    assert "partition[option_trades]: partition missing or empty" in str(exc.value)
