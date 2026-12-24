"""coverage_audit: did we actually capture everything for a given day?

Every other job reports on itself, so a job that never runs reports nothing.
This one asserts what one trading day should have landed, and exits non-zero
when a check fails, so Healthchecks.io and the box CI workflow both show it:

  * ``option_snapshots`` -- sweeps landed vs. sweeps the schedule implies, the
    largest gap between sweeps, and the pre-open and end-of-day sweeps.
  * flat files -- all three datasets in the manifest with rows kept, and the
    partition holds exactly those rows.
  * ``contracts``, ``option_trades``, bars, forwards -- partitions non-empty.
  * ``vol_surface`` -- FAIL without SPXW; WARN without SPX, or when the fit
    dropped an SPXW expiry inside the book.
  * ``rv_forecast`` -- every horizon landed, fit under the BLAS pin.
  * per-underlying ticker coverage -- every root has trades, and no others do.
  * underlying history -- no holes in the window the vendor still serves.
  * the par curve -- how many trading days old the newest row is.
  * websocket capture -- raw files present and ``ws_gap`` events counted.
  * disk runway -- how many days of snapshot growth the volume still holds.

The reasons for the limits are in docs/decisions/coverage-audit-checks.md.

Run: ``python -m ingest.jobs.coverage_audit [--date YYYY-MM-DD]``
(default: the last completed session -- T-1 once the following day's pipeline
has produced it, which is what ``last_completed_session`` works out).
"""

from __future__ import annotations

import json
import shutil
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from ingest.common import landing, market_gate
from ingest.common.cli import run_job
from ingest.common.config import Settings, default_data_root
from ingest.common.logging_utils import JsonlLogger
from ingest.common.rates import DATASET as RATE_DATASET
from ingest.jobs import OPTION_ROOTS, ticker_root, underlying_root
from ingest.jobs.flatfile_pull import CLEAN_DATASET as FLATFILE_CLEAN
from ingest.jobs.flatfile_pull import JOB as FLATFILE_JOB

# Same tuple as pricing.surface.SURFACE_ROOTS. Duplicated so this module
# does not import pricing; test_coverage_audit pins the two equal.
SURFACE_ROOTS = ("SPX", "SPXW")
# The roots a session is incomplete without. Nothing downstream reads SPX, so a
# missing SPX is a WARN.
REQUIRED_SURFACE_ROOTS = ("SPXW",)
# The surface job's name, whose run log records the slices it dropped
# (pricing.surface.JOB, pinned equal by test_coverage_audit), and the longest
# DTE in the book: a dropped slice at or inside it is a hole in the book.
SURFACE_JOB = "surface"
BOOK_MAX_DTE = 45
# Same tuple as signals.har_rv.HORIZONS, duplicated for the same reason.
RV_HORIZONS = (3, 5, 10, 21, 32)

JOB = "coverage_audit"
COVERAGE_NAME = "coverage.json"

# When the previous session's pipeline has finished, in ET: the slot of the
# surface job, its last link (deploy/schedule.json). Before this time a
# session's partitions are not late, only not due.
PIPELINE_DONE_ET = time(12, 15)


def _clean_root(settings: Settings, dataset: str) -> Path:
    return Path(settings.data_root) / "clean" / dataset

# Sweep cadence the schedule installs (one per minute during the session).
SWEEP_INTERVAL_S = 60
# Fraction of expected sweeps below which the day is a FAIL.
SWEEP_MIN_RATIO = 0.95
# Largest tolerated hole between consecutive sweeps.
MAX_SWEEP_GAP_S = 180

# The schedule puts three different things into one partition: a pre-open sweep
# at 09:05, one sweep a minute from 09:30 to 16:30, and an EOD sweep at 16:35.
# The cadence numbers below cover the continuous window only, because the waits
# between the three are longer than MAX_SWEEP_GAP_S by design. The two single
# sweeps are asserted on their own.
SWEEP_WINDOW_OPEN_ET = time(9, 30)
# The cadence runs to close + 30 min. This is not
# market_gate.option_capture_end_et (close + 35), the websocket job's deadline.
SWEEP_TAIL = timedelta(minutes=30)
# A stamp is the moment the sweep *wrote*, about 14 s after it fired, so the
# 16:30 sweep lands just after 16:30:00 and still belongs to the window.
SWEEP_WRITE_GRACE = timedelta(minutes=2)
# The two scheduled singletons, with a tolerance either side for cron jitter
# and sweep duration.
PREOPEN_SWEEP_ET = time(9, 5)
EOD_SWEEP_ET = time(16, 35)
SINGLETON_TOLERANCE = timedelta(minutes=10)
# Underlying roots we expect on every trading day.
EXPECTED_ROOTS = ("SPY", "SPX", "VIX")
# Flat-file datasets flatfile_pull is responsible for.
FLATFILE_DATASETS = ("trades_v1", "minute_aggs_v1", "day_aggs_v1")

# Datasets whose clean partition flatfile_pull still owns, so the manifest row
# count can be checked against it. minute_aggs_v1 is absent on purpose:
# reconcile rewrites option_minute_bars and moves flatfile_pull's file aside.
FLATFILE_OWNED_PARTITIONS = ("trades_v1", "day_aggs_v1")

# How old the par curve may be, in trading days before the audited session. The
# vendor publishes at a steady T-2, so 2 is healthy, 3 to 5 means a run did not
# land (WARN), and more means the job has stopped (FAIL).
RATE_CURVE_WARN_TRADING_DAYS = 2
RATE_CURVE_FAIL_TRADING_DAYS = 5

PASS, WARN, FAIL, SKIP = "PASS", "WARN", "FAIL", "SKIP"


@dataclass
class Check:
    """One assertion about a day's captured data."""

    name: str
    status: str
    detail: str
    data: dict[str, Any] = field(default_factory=dict)


def sweep_window(
    d: date, data_root: Path | str | None = None
) -> tuple[datetime, datetime]:
    """The continuous 1-minute sweep window on ``d`` as ``(open, end)`` ET.

    09:30 to market close + :data:`SWEEP_TAIL`, so a 13:00 early close closes
    the window at 13:30 without special-casing.
    """
    open_et = datetime.combine(d, SWEEP_WINDOW_OPEN_ET, tzinfo=market_gate.ET)
    end_et = market_gate.market_close_et(d, data_root) + SWEEP_TAIL
    return open_et, end_et + SWEEP_WRITE_GRACE


def expected_sweeps(d: date, data_root: Path | str | None = None) -> int:
    """Sweeps the 1-minute schedule should produce inside the window on ``d``.

    Both endpoints fire (cron runs at 09:30 *and* at 16:30), so this is the
    number of minutes spanned plus one.
    """
    open_et, end_et = sweep_window(d, data_root)
    scheduled_span = (end_et - SWEEP_WRITE_GRACE) - open_et
    minutes = int(scheduled_span.total_seconds() // SWEEP_INTERVAL_S)
    return max(minutes + 1, 0) if minutes >= 0 else 0


def _sweep_stamps(settings: Settings, d: date) -> dict[str, list[int]]:
    """Sweep epoch-ms stamps per underlying root from the clean partition."""
    part = _clean_root(settings, "option_snapshots") / f"dt={d.isoformat()}"
    out: dict[str, list[int]] = {}
    for path in part.glob("*.parquet"):
        parts = path.stem.rsplit("-", 2)
        if len(parts) != 3:
            continue
        _label, underlying, epoch = parts
        try:
            out.setdefault(underlying_root(underlying), []).append(int(epoch))
        except ValueError:
            continue
    return {root: sorted(v) for root, v in out.items()}


def _classify_stamps(
    stamps: list[int], d: date, data_root: Path | str | None = None
) -> dict[str, list[int]]:
    """Split one root's sweep stamps by what the schedule intended them to be.

    ``window`` are the continuous 1-minute sweeps, and are the only ones the
    cadence and gap numbers may be computed from. ``preopen`` and ``eod`` are
    the two scheduled singletons. ``stray`` is everything else -- typically a
    sweep run by hand outside the session; reported, never counted.

    ``post_close`` is the early-close case. The schedule cannot know the NYSE
    calendar, so on a 13:00 close it keeps sweeping to 16:30. Those sweeps are
    the schedule working as installed: they are counted, never asserted on.
    """
    open_et, end_et = sweep_window(d, data_root)
    preopen_at = datetime.combine(d, PREOPEN_SWEEP_ET, tzinfo=market_gate.ET)
    eod_at = datetime.combine(d, EOD_SWEEP_ET, tzinfo=market_gate.ET)
    # The cadence's hard stop on any day: regular close + tail + write grace.
    cadence_end = (
        datetime.combine(d, market_gate.REGULAR_CLOSE, tzinfo=market_gate.ET)
        + SWEEP_TAIL + SWEEP_WRITE_GRACE
    )
    early_close = d in market_gate.load_early_closes(data_root)
    out: dict[str, list[int]] = {
        "window": [], "preopen": [], "eod": [], "post_close": [], "stray": [],
    }
    for ms in stamps:
        at = datetime.fromtimestamp(ms / 1000.0, tz=market_gate.ET)
        if open_et <= at <= end_et:
            out["window"].append(ms)
        elif abs(at - preopen_at) <= SINGLETON_TOLERANCE:
            out["preopen"].append(ms)
        elif early_close and end_et < at <= cadence_end:
            # Test this before the EOD tolerance. On an early close the cadence
            # still fires at 16:25-16:30, inside that tolerance, and would
            # stand in for a missing EOD sweep.
            out["post_close"].append(ms)
        elif abs(at - eod_at) <= SINGLETON_TOLERANCE:
            out["eod"].append(ms)
        else:
            out["stray"].append(ms)
    return {k: sorted(v) for k, v in out.items()}


def check_snapshots(settings: Settings, d: date) -> list[Check]:
    """Snapshot cadence and continuity -- the irreplaceable dataset."""
    stamps = _sweep_stamps(settings, d)
    expected = expected_sweeps(d, settings.data_root)
    checks: list[Check] = []
    missing_preopen: list[str] = []
    missing_eod: list[str] = []
    for root in EXPECTED_ROOTS:
        parts = _classify_stamps(stamps.get(root, []), d, settings.data_root)
        got = parts["window"]
        if not parts["preopen"]:
            missing_preopen.append(root)
        if not parts["eod"]:
            missing_eod.append(root)
        if not got:
            checks.append(Check(
                f"snapshots[{root}]", FAIL,
                f"no in-session sweeps landed (expected ~{expected})",
                {"sweeps": 0, "expected": expected,
                 "preopen": len(parts["preopen"]), "eod": len(parts["eod"]),
                 "post_close": len(parts["post_close"]),
                 "stray": len(parts["stray"])},
            ))
            continue
        ratio = len(got) / expected if expected else 1.0
        gaps = [
            (got[i + 1] - got[i]) / 1000.0 for i in range(len(got) - 1)
        ]
        max_gap = max(gaps) if gaps else 0.0
        status = PASS
        notes = []
        if ratio < SWEEP_MIN_RATIO:
            status = FAIL
            notes.append(f"only {ratio:.0%} of expected sweeps")
        if max_gap > MAX_SWEEP_GAP_S:
            status = FAIL if status == FAIL else WARN
            notes.append(f"largest gap {max_gap:.0f}s")
        if parts["stray"]:
            notes.append(f"{len(parts['stray'])} sweep(s) outside the schedule")
        checks.append(Check(
            f"snapshots[{root}]", status,
            f"{len(got)}/{expected} sweeps"
            + (f" -- {'; '.join(notes)}" if notes else ""),
            {"sweeps": len(got), "expected": expected,
             "ratio": round(ratio, 4), "max_gap_s": round(max_gap, 1),
             "preopen": len(parts["preopen"]), "eod": len(parts["eod"]),
             "post_close": len(parts["post_close"]),
             "stray": len(parts["stray"])},
        ))
    # Only the pre-open sweep has the prior session's settled open interest, and
    # drift_check reprices the EOD sweep.
    checks.append(Check(
        "snapshots_preopen",
        FAIL if missing_preopen else PASS,
        f"missing for {', '.join(missing_preopen)}" if missing_preopen
        else f"present for {', '.join(EXPECTED_ROOTS)}",
        {"missing": missing_preopen},
    ))
    checks.append(Check(
        "snapshots_eod",
        FAIL if missing_eod else PASS,
        f"missing for {', '.join(missing_eod)}" if missing_eod
        else f"present for {', '.join(EXPECTED_ROOTS)}",
        {"missing": missing_eod},
    ))
    return checks


def check_flatfiles(settings: Settings, d: date) -> list[Check]:
    """All three flat-file datasets pulled, with rows kept."""
    path = landing.meta_path("flatfile_manifest.json", data_root=settings.data_root)
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        manifest = []
    day = d.isoformat()
    entries = {
        e["dataset"]: e for e in manifest
        if isinstance(e, dict) and e.get("date") == day
    }
    checks: list[Check] = []
    for dataset in FLATFILE_DATASETS:
        entry = entries.get(dataset)
        if entry is None:
            checks.append(Check(
                f"flatfile[{dataset}]", FAIL, "not in manifest", {}))
        elif not entry.get("rows_kept"):
            checks.append(Check(
                f"flatfile[{dataset}]", FAIL,
                f"pulled but kept 0 rows (rows_in={entry.get('rows_in')})",
                dict(entry)))
        else:
            checks.append(Check(
                f"flatfile[{dataset}]", PASS,
                f"{entry['rows_kept']:,} rows kept of {entry.get('rows_in', 0):,}",
                {"rows_kept": entry["rows_kept"], "rows_in": entry.get("rows_in")}))
        # At rows_kept 0 the check above already failed.
        if dataset in FLATFILE_OWNED_PARTITIONS and entry and entry.get("rows_kept"):
            checks.append(_check_flatfile_partition(settings, dataset, entry, d))
    return checks


def _flatfile_partition_rows(
    settings: Settings, clean_dataset: str, d: date
) -> tuple[int, int]:
    """``(rows, files)`` that flatfile_pull wrote into a clean partition.

    Only this job's own files count, because other jobs land in the same
    partitions. ``(-1, -1)`` when a file will not open.
    """
    import pyarrow.parquet as pq
    part = _clean_root(settings, clean_dataset) / f"dt={d.isoformat()}"
    total = files = 0
    for path in sorted(part.glob(f"{FLATFILE_JOB}-*.parquet")):
        try:
            total += pq.ParquetFile(path).metadata.num_rows
        except Exception:  # noqa: BLE001 - a corrupt file is a finding, not a crash
            return -1, -1
        files += 1
    return total, files


def _check_flatfile_partition(
    settings: Settings, dataset: str, entry: dict[str, Any], d: date
) -> Check:
    """The partition holds exactly the rows the manifest says were written.

    flatfile_pull writes exactly one file per dataset per date, so more rows
    than ``rows_kept`` means a second write, and fewer means lost output.
    ``partition[...]`` cannot see either: it only asks for a non-empty one.
    """
    name = f"flatfile_partition[{dataset}]"
    kept = entry.get("rows_kept") or 0
    rows, files = _flatfile_partition_rows(settings, FLATFILE_CLEAN[dataset], d)
    data = {"rows": rows, "files": files, "rows_kept": kept}
    if rows < 0:
        return Check(name, FAIL, "unreadable parquet in partition", {"rows_kept": kept})
    if files == 0:
        return Check(name, FAIL,
                     f"manifest kept {kept:,} rows but no {FLATFILE_JOB} file is there",
                     data)
    if rows == kept:
        return Check(name, PASS, f"{rows:,} rows in 1 file" if files == 1
                     else f"{rows:,} rows across {files} files", data)
    if files > 1 and kept and rows == kept * files:
        return Check(name, FAIL,
                     f"{files} copies of the same {kept:,} rows -- duplicate write",
                     data)
    return Check(name, FAIL,
                 f"{rows:,} rows in {files} file(s), manifest kept {kept:,}", data)


def _partition_rows(settings: Settings, dataset: str, d: date) -> int:
    """Total rows across a clean partition (0 when absent)."""
    import pyarrow.parquet as pq
    part = _clean_root(settings, dataset) / f"dt={d.isoformat()}"
    total = 0
    for path in part.glob("*.parquet"):
        try:
            total += pq.ParquetFile(path).metadata.num_rows
        except Exception:  # noqa: BLE001 - a corrupt file is a finding, not a crash
            return -1
    return total


def check_partitions(settings: Settings, d: date) -> list[Check]:
    """Clean partitions that should be non-empty for a trading day."""
    checks = []
    for dataset in ("contracts", "option_trades", "option_minute_bars",
                    "option_day_bars", "forwards"):
        rows = _partition_rows(settings, dataset, d)
        if rows < 0:
            checks.append(Check(f"partition[{dataset}]", FAIL,
                                "unreadable parquet in partition", {}))
        elif rows == 0:
            checks.append(Check(f"partition[{dataset}]", FAIL,
                                "partition missing or empty", {"rows": 0}))
        else:
            checks.append(Check(f"partition[{dataset}]", PASS,
                                f"{rows:,} rows", {"rows": rows}))
    return checks


def _partition_underlyings(settings: Settings, dataset: str, d: date) -> set[str] | None:
    """Distinct ``underlying`` values in a clean partition; None if unreadable."""
    import pyarrow.parquet as pq
    part = _clean_root(settings, dataset) / f"dt={d.isoformat()}"
    found: set[str] = set()
    for path in part.glob("*.parquet"):
        try:
            values = pq.read_table(path, columns=["underlying"]).column("underlying").to_pylist()
        except Exception:  # noqa: BLE001 - a corrupt file is a finding, not a crash
            return None
        found.update(str(v) for v in values if v is not None)
    return found


def _dropped_slices(settings: Settings, d: date) -> list[dict[str, Any]]:
    """The slices the surface job's last completed run for ``d`` dropped.

    Read from its run log, since the dataset holds only the slices that
    landed. The last completed run is the newest log carrying the job's
    ``surface`` summary event; an earlier or failed run is not what landed.
    """
    log_dir = Path(settings.log_root) / SURFACE_JOB / f"dt={d.isoformat()}"
    logs = sorted(log_dir.glob("*.log"), key=lambda p: p.stem, reverse=True) \
        if log_dir.is_dir() else []
    for path in logs:
        events = []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
        if any(e.get("event") == "surface" for e in events):
            return [e for e in events if e.get("event") == "surface_slice_dropped"]
    return []


def check_vol_surface(settings: Settings, d: date) -> list[Check]:
    """Yesterday's fitted smile landed -- a silent skip is as invisible as a capture hole.

    Derived, so a missed day is rebuilt with ``scripts/build_surface.py``. FAIL
    when the partition is missing or SPXW is absent. WARN when only SPX is,
    because each root lands on its own (``pricing.surface.build_session``), and
    WARN when the fit dropped an SPXW expiry at or inside ``BOOK_MAX_DTE``.
    """
    rows = _partition_rows(settings, "vol_surface", d)
    if rows < 0:
        return [Check("vol_surface", FAIL, "unreadable parquet in partition", {})]
    if rows == 0:
        return [Check("vol_surface", FAIL, "partition missing or empty", {"rows": 0})]
    roots = _partition_underlyings(settings, "vol_surface", d)
    if roots is None:
        return [Check("vol_surface", FAIL, "unreadable parquet in partition", {})]
    missing = [r for r in SURFACE_ROOTS if r not in roots]
    dropped = _dropped_slices(settings, d)
    in_book = sorted(
        f"{e.get('root')} {e.get('expiry')} ({e.get('dte')}d)" for e in dropped
        if e.get("root") in REQUIRED_SURFACE_ROOTS
        and isinstance(e.get("dte"), int) and e["dte"] <= BOOK_MAX_DTE
    )
    data = {"rows": rows, "roots": sorted(roots), "missing": missing,
            "dropped": len(dropped), "dropped_in_book": in_book}
    if missing:
        required = [r for r in missing if r in REQUIRED_SURFACE_ROOTS]
        detail = f"missing roots {missing}"
        if in_book:
            detail += f"; dropped in the book: {', '.join(in_book)}"
        return [Check("vol_surface", FAIL if required else WARN, detail, data)]
    if in_book:
        return [Check("vol_surface", WARN,
                      f"{rows:,} slices; dropped in the book: {', '.join(in_book)}", data)]
    detail = f"{rows:,} slices" + (f", {len(dropped)} dropped past the book" if dropped else "")
    return [Check("vol_surface", PASS, detail, data)]


def check_rv_forecast(settings: Settings, d: date) -> list[Check]:
    """Yesterday's HAR-RV forecast landed at every horizon, pinned.

    Derived, so a missed day is rebuilt with ``scripts/build_rv_forecast.py``. A
    missing horizon is a FAIL, since the writer emits all of them or raises. A
    null ``blas_threads`` is a WARN: the row is usable, but a rebuild cannot
    reproduce it.
    """
    import pyarrow.parquet as pq
    part = _clean_root(settings, "rv_forecast") / f"dt={d.isoformat()}"
    horizons: set[int] = set()
    unpinned = null_horizons = 0
    for path in part.glob("*.parquet"):
        try:
            table = pq.read_table(path, columns=["horizon", "blas_threads"])
        except Exception:  # noqa: BLE001 - a corrupt file is a finding, not a crash
            return [Check("rv_forecast", FAIL, "unreadable parquet in partition", {})]
        values = table.column("horizon").to_pylist()
        null_horizons += sum(h is None for h in values)
        horizons.update(int(h) for h in values if h is not None)
        unpinned += table.column("blas_threads").null_count
    if null_horizons:
        # A malformed row. Report it, so int(None) cannot end the whole audit.
        return [Check(
            "rv_forecast", FAIL,
            f"{null_horizons} rows with a null horizon",
            {"null_horizons": null_horizons, "horizons": sorted(horizons)},
        )]
    if not horizons:
        return [Check("rv_forecast", FAIL, "partition missing or empty", {"rows": 0})]
    missing = [h for h in RV_HORIZONS if h not in horizons]
    if missing:
        return [Check(
            "rv_forecast", FAIL,
            f"missing horizons {missing}",
            {"horizons": sorted(horizons), "missing": missing},
        )]
    if unpinned:
        return [Check(
            "rv_forecast", WARN,
            f"{unpinned} rows fit without the BLAS pin",
            {"horizons": sorted(horizons), "unpinned": unpinned},
        )]
    return [Check(
        "rv_forecast", PASS,
        f"{len(horizons)} horizons, pinned",
        {"horizons": sorted(horizons)},
    )]


def check_underlying_coverage(settings: Settings, d: date) -> list[Check]:
    """Per-underlying ticker counts, so a one-sided hole cannot hide.

    A run can log thousands of tickers and still hold almost none for one root.
    """
    import pyarrow.parquet as pq

    part = _clean_root(settings, "option_trades") / f"dt={d.isoformat()}"
    counts: dict[str, int] = {}
    for path in part.glob("*.parquet"):
        try:
            tickers = pq.read_table(path, columns=["ticker"]).column("ticker").to_pylist()
        except Exception:  # noqa: BLE001
            continue
        for ticker in tickers:
            root = ticker_root(ticker)
            if root:
                counts[root] = counts.get(root, 0) + 1

    if not counts:
        return [Check("underlying_coverage", FAIL,
                      "no option_trades rows to attribute", {})]

    checks = [Check("underlying_coverage", PASS,
                    ", ".join(f"{k}={v:,}" for k, v in sorted(counts.items())),
                    dict(counts))]
    for root in OPTION_ROOTS:
        if counts.get(root, 0) == 0:
            checks.append(Check(f"underlying[{root}]", FAIL,
                                "zero trades captured for this root", {}))

    # Other roots mean the ticker filter lets in other underlyings, such as SPXL.
    foreign = {k: v for k, v in counts.items() if k not in OPTION_ROOTS}
    if foreign:
        checks.append(Check(
            "ticker_purity", FAIL,
            "foreign roots in option_trades: "
            + ", ".join(f"{k}={v:,}" for k, v in sorted(foreign.items())),
            dict(foreign)))
    else:
        checks.append(Check("ticker_purity", PASS,
                            f"only {'/'.join(OPTION_ROOTS)} present", {}))
    return checks


# The vendor serves equity aggregates only inside a ROLLING two-year window, so
# a session that is not fetched in time is lost. Held a week short of the edge,
# so an expected 403 is not reported as a gap.
UNDERLYING_ENTITLEMENT_DAYS = 365 * 2 - 7
# Sessions this close to falling out of the window are the last chance to
# fetch them, so a hole there is a FAIL rather than a WARN.
UNDERLYING_EDGE_DAYS = 30
UNDERLYING_DATASETS = ("underlying_minute_bars", "underlying_day_bars")


def _window_sessions(settings: Settings, start: date, end: date) -> list[date]:
    """Real sessions in ``[start, end]``, per the vendor's own record.

    Never use ``market_gate.is_trading_day`` here: holidays.json lists only
    coming holidays, so every past one would look like a missing session. See
    docs/decisions/session-oracle.md.
    """
    from ingest.jobs.flatfile_pull import manifest_dates

    return sorted(
        d for d in (
            date.fromisoformat(x)
            for x in manifest_dates(Path(settings.data_root))
        )
        if start <= d <= end
    )


def _missing_sessions(
    settings: Settings, dataset: str, sessions: list[date]
) -> list[date]:
    """Sessions with no clean partition for ``dataset``."""
    root = _clean_root(settings, dataset)
    out = []
    for day in sessions:
        part = root / f"dt={day.isoformat()}"
        if not part.is_dir() or not any(part.glob("*.parquet")):
            out.append(day)
    return out


def check_underlying_window(
    settings: Settings, d: date, today: date | None = None
) -> list[Check]:
    """Underlying history, against the window the plan will still serve.

    Did yesterday's run land, and is any history missing that can still be
    fetched? Sessions about to expire are called out separately.
    """
    checks: list[Check] = []
    # Count the window from today, not from the audited day: the vendor's limit
    # does not move when an older date is audited by hand.
    today = today or market_gate.today_et()
    window_start = today - timedelta(days=UNDERLYING_ENTITLEMENT_DAYS)
    if window_start > d:
        return [Check("underlying_window", SKIP,
                      f"audited day {d.isoformat()} is older than the "
                      f"entitlement boundary {window_start.isoformat()}", {})]
    edge_end = window_start + timedelta(days=UNDERLYING_EDGE_DAYS)
    sessions = _window_sessions(settings, window_start, d)
    if not sessions:
        return [Check("underlying_window", SKIP,
                      "no flat-file manifest to enumerate sessions from", {})]

    for dataset in UNDERLYING_DATASETS:
        part = _clean_root(settings, dataset) / f"dt={d.isoformat()}"
        if part.is_dir() and any(part.glob("*.parquet")):
            checks.append(Check(f"{dataset}[{d}]", PASS, "session captured", {}))
        else:
            checks.append(Check(f"{dataset}[{d}]", FAIL,
                                "no partition -- the daily run did not land", {}))

        missing = _missing_sessions(settings, dataset, sessions)
        expiring = [m for m in missing if m <= edge_end]
        total = len(missing)
        detail = (f"{total} missing of {len(sessions)} sessions in the "
                  f"fetchable window {window_start.isoformat()}..{d.isoformat()}")
        data = {"missing": total, "expiring": len(expiring),
                "sessions": len(sessions),
                "window_start": window_start.isoformat()}
        if expiring:
            checks.append(Check(
                f"{dataset}_window", FAIL,
                f"{detail}; {len(expiring)} of them expire within "
                f"{UNDERLYING_EDGE_DAYS} days (oldest {expiring[0].isoformat()}) "
                "-- these are unrecoverable once they age out",
                data))
        elif total:
            checks.append(Check(f"{dataset}_window", WARN,
                                detail + " -- still fetchable, backfill with "
                                "scripts/backfill_underlying.py", data))
        else:
            checks.append(Check(f"{dataset}_window", PASS,
                                f"complete back to {window_start.isoformat()}", data))
    return checks


def check_websocket(settings: Settings, d: date, logger: JsonlLogger) -> list[Check]:
    """Websocket capture produced files, and how many reconnect gaps."""
    raw = Path(settings.data_root) / "raw" / "option_minute_bars_ws" / f"dt={d.isoformat()}"
    files = sorted(raw.glob("*.jsonl*")) if raw.is_dir() else []
    total = sum(f.stat().st_size for f in files)

    log_dir = Path(settings.log_root) / "ws_minute_bars" / f"dt={d.isoformat()}"
    gaps = 0
    if log_dir.is_dir():
        for path in log_dir.glob("*.log"):
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                if '"ws_gap"' in line:
                    gaps += 1

    if not files:
        return [Check("websocket", FAIL,
                      "no capture files -- the WS job did not run or wrote nothing",
                      {"files": 0, "bytes": 0, "ws_gap_events": gaps})]
    status = WARN if gaps > 5 else PASS
    return [Check("websocket", status,
                  f"{len(files)} files, {total / 1e6:.1f} MB, {gaps} ws_gap events",
                  {"files": len(files), "bytes": total, "ws_gap_events": gaps})]


# Disk runway thresholds, in days of continued snapshot growth (~1.7 GB a day).
# option_snapshots must never stop, and prune_raw.sh does not touch it.
DISK_WARN_DAYS = 180
DISK_FAIL_DAYS = 60
# Partitions sampled to estimate daily growth. Enough to smooth a short
# session or a half-captured day, few enough to stay cheap.
DISK_SAMPLE_PARTITIONS = 5


def _partition_bytes(part: Path) -> int:
    return sum(f.stat().st_size for f in part.glob("*.parquet") if f.is_file())


def daily_snapshot_growth(settings: Settings, through: date) -> tuple[float, int]:
    """Bytes/day of ``option_snapshots`` growth, and how many days were sampled.

    Partitions after ``through`` are left out: today's is still being written.
    The busiest sampled day is used, not the mean, so short days cannot make the
    runway look longer than it is.
    """
    root = _clean_root(settings, "option_snapshots")
    if not root.is_dir():
        return 0.0, 0
    parts = sorted(
        (p for p in root.glob("dt=*") if p.is_dir() and p.name[3:] <= through.isoformat()),
        key=lambda p: p.name,
    )[-DISK_SAMPLE_PARTITIONS:]
    sizes = [b for b in (_partition_bytes(p) for p in parts) if b > 0]
    if not sizes:
        return 0.0, 0
    return float(max(sizes)), len(sizes)


def check_disk(settings: Settings, d: date) -> list[Check]:
    """Days of runway left on the warehouse volume at current growth."""
    try:
        usage = shutil.disk_usage(Path(settings.data_root))
    except OSError as exc:
        return [Check("disk_runway", FAIL,
                      f"cannot stat {settings.data_root}: {exc}", {})]

    per_day, sampled = daily_snapshot_growth(settings, d)
    free_gb = usage.free / 1e9
    data = {
        "free_bytes": usage.free,
        "total_bytes": usage.total,
        "snapshot_bytes_per_day": round(per_day),
        "sampled_partitions": sampled,
    }
    if per_day <= 0:
        return [Check("disk_runway", SKIP,
                      f"{free_gb:,.0f} GB free -- no growth sample yet", data)]
    days = usage.free / per_day
    data["days_remaining"] = round(days, 1)
    status = PASS
    if days < DISK_FAIL_DAYS:
        status = FAIL
    elif days < DISK_WARN_DAYS:
        status = WARN
    return [Check(
        "disk_runway", status,
        f"{free_gb:,.0f} GB free -- {days:,.0f} days at "
        f"{per_day / 1e9:.2f} GB/day of snapshots",
        data,
    )]


def check_rate_curve(settings: Settings, d: date) -> list[Check]:
    """Is the discount curve the day was priced against actually current?

    Nothing else notices an old curve: ``load_curve`` returns the newest row at
    or before the session, however old it is, and every IV still inverts.

    Reads the parquet directly and not through ``load_curve``, so the check
    stays independent of that function's selection rule.
    """
    import pyarrow.parquet as pq

    root = _clean_root(settings, RATE_DATASET)
    if not root.is_dir():
        return [Check("rate_curve", FAIL,
                      f"no {RATE_DATASET} data under {root} -- "
                      "every IV inversion is running on a fallback rate", {})]

    want = d.isoformat()
    newest: str | None = None
    # Every partition, because `dt=` is the ingestion run date, not the curve
    # date. Same rule as ingest.common.rates._history.
    for part in sorted(root.glob("dt=*")):
        for path in sorted(part.glob("*.parquet")):
            try:
                dates = pq.read_table(path, columns=["date"]).column("date").to_pylist()
            except Exception:  # noqa: BLE001 - a corrupt file is a finding, not a crash
                return [Check("rate_curve", FAIL,
                              f"unreadable parquet in {part.name}", {})]
            for row in dates:
                s = str(row or "")
                if s and s <= want and (newest is None or s > newest):
                    newest = s

    if newest is None:
        return [Check("rate_curve", FAIL,
                      f"no {RATE_DATASET} row at or before {want}", {})]

    # Trading days, so a weekend or a holiday does not read as an old curve.
    gap = 0
    cursor = d
    curve_date = date.fromisoformat(newest)
    while cursor > curve_date and gap <= RATE_CURVE_FAIL_TRADING_DAYS + 1:
        cursor = market_gate.previous_trading_day(cursor, data_root=settings.data_root)
        gap += 1

    data = {"curve_date": newest, "trading_days_stale": gap}
    detail = (f"newest curve {newest}, {gap} trading day"
              f"{'' if gap == 1 else 's'} before {want}")
    if gap > RATE_CURVE_FAIL_TRADING_DAYS:
        return [Check("rate_curve", FAIL,
                      detail + " -- rates_sync has stopped landing; everything "
                      "priced since is discounting off a frozen curve", data)]
    if gap > RATE_CURVE_WARN_TRADING_DAYS:
        return [Check("rate_curve", WARN,
                      detail + f" -- expected {RATE_CURVE_WARN_TRADING_DAYS} "
                      "at the vendor's steady T-2; a run probably did not land",
                      data)]
    return [Check("rate_curve", PASS, detail, data)]


def run_checks(settings: Settings, d: date, logger: JsonlLogger) -> list[Check]:
    """Every check for one trading day."""
    checks: list[Check] = []
    checks += check_snapshots(settings, d)
    checks += check_flatfiles(settings, d)
    checks += check_partitions(settings, d)
    checks += check_vol_surface(settings, d)
    checks += check_rv_forecast(settings, d)
    checks += check_underlying_coverage(settings, d)
    checks += check_underlying_window(settings, d)
    checks += check_rate_curve(settings, d)
    checks += check_websocket(settings, d, logger)
    checks += check_disk(settings, d)
    return checks


def _render(d: date, checks: list[Check]) -> str:
    """PASS/FAIL table, in the style of ``ingest.entitlements``."""
    width = max(len(c.name) for c in checks) if checks else 10
    lines = [f"coverage_audit -- {d.isoformat()}", "-" * (width + 60)]
    for c in checks:
        lines.append(f"{c.status:<5} {c.name:<{width}}  {c.detail}")
    counts: dict[str, int] = {}
    for c in checks:
        counts[c.status] = counts.get(c.status, 0) + 1
    lines.append("-" * (width + 60))
    lines.append("  ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return "\n".join(lines)


class CoverageError(RuntimeError):
    """Raised when any check fails, so run_job exits 1 and pings /fail."""


def _main_fn(args, settings: Settings, logger: JsonlLogger):
    d = date.fromisoformat(args.date)
    checks = run_checks(settings, d, logger)

    for c in checks:
        logger.log("coverage", check=c.name, status=c.status, detail=c.detail, **c.data)
    print(_render(d, checks), file=sys.stderr)

    payload = {
        "date": d.isoformat(),
        "generated_at": market_gate.now_et().isoformat(),
        "checks": [
            {"name": c.name, "status": c.status, "detail": c.detail, **c.data}
            for c in checks
        ],
    }
    if not args.dry_run:
        path = landing.meta_path(COVERAGE_NAME, data_root=settings.data_root)
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    failures = [c for c in checks if c.status == FAIL]
    summary = {
        "rows": len(checks),
        "date": d.isoformat(),
        "failed": len(failures),
        "warned": len([c for c in checks if c.status == WARN]),
    }
    if failures:
        raise CoverageError(
            f"{len(failures)} coverage check(s) failed for {d}: "
            + "; ".join(f"{c.name}: {c.detail}" for c in failures)
        )
    return summary


def last_completed_session(
    data_root: Path | str | None = None, now: datetime | None = None
) -> date:
    """The newest session this audit can fairly grade: T-1, but not too early.

    A session's data is produced on the *following* day, by a chain that ends
    with the surface job at 12:15 ET. So this is the newest trading day whose
    following calendar day has passed 12:15 ET. On a Monday that is Friday,
    which Saturday's run processed.

    This only moves the *default* date. Every check stays as strict.
    """
    now = now or market_gate.now_et()
    d = market_gate.previous_trading_day(now.date(), data_root)
    while datetime.combine(
        d + timedelta(days=1), PIPELINE_DONE_ET, tzinfo=now.tzinfo
    ) > now:
        d = market_gate.previous_trading_day(d, data_root)
    return d


def main(argv: list[str] | None = None) -> None:
    """Entry point; defaults --date to the last completed session, then run_job.

    The date must be resolved before ``run_job``: on the Saturday run, its
    market gate would otherwise exit 0.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    # The configured root, because Settings.load() has not run yet.
    if not any(a == "--date" or a.startswith("--date=") for a in argv):
        target = last_completed_session(default_data_root())
        argv += ["--date", target.isoformat()]
    run_job(JOB, _main_fn, argv)


if __name__ == "__main__":
    main()
