"""history_audit: is every trading day in the archive actually present?

``coverage_audit`` answers "did today work"; this answers "is the history
complete". The hard part is telling a market holiday from a hole:
``_meta/holidays.json`` holds only days ahead, so the vendor decides. They
publish a flat file for every session and none for a closed day, which makes a
HEAD on the trades object the oracle. Only dates with nothing on disk are
probed, and every answer is cached in ``_meta/trading_days.json``.
See docs/decisions/session-oracle.md.

Run: ``python -m ingest.jobs.history_audit [--start YYYY-MM-DD]
[--end YYYY-MM-DD] [--offline]``

``run_job`` gates on the *run* date, but the subject here is the archive.
``--date`` therefore defaults to the previous trading day, so the weekly
Saturday run gates on Friday's session and needs no ``--force``.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from ingest.common import landing, market_gate
from ingest.common.cli import run_job
from ingest.common.config import Settings, default_data_root
from ingest.common.logging_utils import JsonlLogger

# Moved to market_gate so pricing/ can read the calendar without importing a
# job module; re-exported here for scripts/build_*.py and existing callers.
from ingest.common.market_gate import CALENDAR_NAME, load_calendar, save_calendar  # noqa: F401

JOB = "history_audit"
COVERAGE_NAME = "history_coverage.json"

# Clean datasets flatfile_pull is responsible for, keyed by the flat-file
# dataset that produces them. Every one of these must be present on a session
# day; a date carrying some but not all of them is a partial write, which is
# worse than a clean absence because a whole-partition read still returns rows.
CLEAN_DATASETS = ("option_trades", "option_minute_bars", "option_day_bars")

# The vendor object that decides whether a date was a session.
ORACLE_DATASET = "trades_v1"

OK, GAP, PARTIAL, HOLIDAY, UNKNOWN = "OK", "GAP", "PARTIAL", "HOLIDAY", "UNKNOWN"

# Verdicts that mean data we should have is not there.
BAD = (GAP, PARTIAL)

# A vendor 404 for a recent day can just mean the file is not published yet, so
# it counts as a holiday only with other evidence: the vendor's own holiday
# list, or a later session in the same audit (the vendor publishes in date
# order). Without either, it is trusted at this many calendar days old.
# See docs/decisions/session-oracle.md.
HOLIDAY_MIN_AGE_DAYS = 7


@dataclass
class DayStatus:
    """What the archive holds for one candidate session day."""

    day: date
    verdict: str
    present: dict[str, bool] = field(default_factory=dict)

    @property
    def missing(self) -> list[str]:
        return [ds for ds, ok in sorted(self.present.items()) if not ok]


def _partition_has_rows(settings: Settings, dataset: str, d: date) -> bool:
    """True when the clean partition holds at least one non-empty parquet.

    Presence of the directory is not enough: an interrupted write can leave a
    partition that exists and contains nothing.
    """
    part = Path(settings.data_root) / "clean" / dataset / f"dt={d.isoformat()}"
    if not part.is_dir():
        return False
    import pyarrow.parquet as pq
    for path in part.glob("*.parquet"):
        try:
            if pq.ParquetFile(path).metadata.num_rows > 0:
                return True
        except Exception:  # noqa: BLE001 - an unreadable file is not presence
            continue
    return False


def candidate_days(start: date, end: date) -> list[date]:
    """Weekdays in ``[start, end]`` -- the only dates that can be sessions."""
    days, d = [], start
    while d <= end:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def _vendor_has_session(s3: Any, bucket: str, d: date) -> bool | None:
    """True/False from the vendor, or None when the answer is unavailable.

    A 404 is a closed market. Anything else (a 403, a network failure) is *not*
    evidence of a holiday, so the day is reported UNKNOWN.
    """
    from botocore.exceptions import ClientError

    from ingest.jobs.flatfile_pull import s3_key

    try:
        s3.head_object(Bucket=bucket, Key=s3_key(ORACLE_DATASET, d))
        return True
    except ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        return False if status == 404 else None
    except Exception:  # noqa: BLE001 - unreachable vendor is not a holiday
        return None


def audit_range(
    settings: Settings,
    start: date,
    end: date,
    logger: JsonlLogger | None = None,
    offline: bool = False,
    s3_factory: Any = None,
) -> tuple[list[DayStatus], dict[str, bool]]:
    """Classify every weekday in the range; returns (statuses, calendar).

    The vendor is consulted lazily: a date whose data is all present is a
    session by definition and never needs a probe, so a complete archive
    performs no network calls at all.
    """
    calendar = load_calendar(settings.data_root)
    statuses: list[DayStatus] = []
    s3 = None
    today = market_gate.today_et()
    announced_closed = market_gate.load_holidays(settings.data_root)
    # Recent 404s that are waiting for evidence, by their index in statuses.
    deferred: dict[int, date] = {}

    for d in candidate_days(start, end):
        present = {ds: _partition_has_rows(settings, ds, d) for ds in CLEAN_DATASETS}
        if all(present.values()):
            calendar[d.isoformat()] = True
            statuses.append(DayStatus(d, OK, present))
            continue
        if any(present.values()):
            # Some datasets landed, so the market was open. No probe needed.
            calendar[d.isoformat()] = True
            statuses.append(DayStatus(d, PARTIAL, present))
            continue

        known = calendar.get(d.isoformat())
        if known is None and not offline:
            if s3 is None:
                from ingest.common.s3 import s3_client
                s3 = s3_client(settings) if s3_factory is None else s3_factory()
            answer = _vendor_has_session(s3, settings.massive_s3_bucket, d)
            # Saving False would stop this day from ever being asked about
            # again, so leave it UNKNOWN and ask on the next run.
            too_recent = (
                answer is False
                and (today - d).days < HOLIDAY_MIN_AGE_DAYS
                and d not in announced_closed
            )
            if too_recent:
                deferred[len(statuses)] = d
            known = None if too_recent else answer
            if known is not None:
                calendar[d.isoformat()] = known
            if logger is not None:
                # session is the answer the audit uses, so a too-recent 404
                # logs None (UNKNOWN), never False, which reads as a holiday.
                logger.log("history_probe", date=d.isoformat(), session=known,
                           too_recent=too_recent)

        if known is True:
            statuses.append(DayStatus(d, GAP, present))
        elif known is False:
            statuses.append(DayStatus(d, HOLIDAY, present))
        else:
            statuses.append(DayStatus(d, UNKNOWN, present))

    # A later session in this audit proves a deferred 404 was a closure.
    for i, d in deferred.items():
        if any(calendar.get(s.day.isoformat()) is True for s in statuses[i + 1:]):
            calendar[d.isoformat()] = False
            statuses[i] = DayStatus(d, HOLIDAY, statuses[i].present)
            if logger is not None:
                logger.log("history_probe_settled", date=d.isoformat(),
                           reason="later session in the same audit")

    return statuses, calendar


def _render(start: date, end: date, statuses: list[DayStatus]) -> str:
    """Summary counts, then every date that needs attention."""
    counts: dict[str, int] = {}
    for s in statuses:
        counts[s.verdict] = counts.get(s.verdict, 0) + 1
    lines = [
        f"history_audit -- {start.isoformat()} .. {end.isoformat()}",
        "-" * 78,
        "  ".join(f"{k}={v}" for k, v in sorted(counts.items())),
    ]
    problems = [s for s in statuses if s.verdict in BAD or s.verdict == UNKNOWN]
    if problems:
        lines.append("-" * 78)
        for s in problems:
            detail = ",".join(s.missing) if s.verdict == PARTIAL else "no data"
            lines.append(f"{s.verdict:<8} {s.day.isoformat()}  {detail}")
    lines.append("-" * 78)
    return "\n".join(lines)


class HistoryGapError(RuntimeError):
    """Raised when a session day is missing, so run_job exits 1 and pings /fail."""


def _default_start(settings: Settings) -> date:
    """Earliest date the archive has raw flat files for."""
    raw = Path(settings.data_root) / "raw" / "flatfiles" / ORACLE_DATASET
    days = sorted(p.name[3:] for p in raw.glob("dt=*") if p.is_dir())
    return date.fromisoformat(days[0]) if days else market_gate.today_et()


def _main_fn(args, settings: Settings, logger: JsonlLogger):
    start = date.fromisoformat(args.start) if getattr(args, "start", None) else \
        _default_start(settings)
    end = date.fromisoformat(args.end) if getattr(args, "end", None) else \
        market_gate.previous_trading_day(market_gate.today_et(), settings.data_root)

    statuses, calendar = audit_range(
        settings, start, end, logger, offline=getattr(args, "offline", False)
    )

    for s in statuses:
        if s.verdict != OK:
            logger.log("history_day", date=s.day.isoformat(), verdict=s.verdict,
                       missing=s.missing)
    print(_render(start, end, statuses), file=sys.stderr)

    payload = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "generated_at": market_gate.now_et().isoformat(),
        "days": [
            {"date": s.day.isoformat(), "verdict": s.verdict, "missing": s.missing}
            for s in statuses if s.verdict != OK
        ],
    }
    if not args.dry_run:
        landing.meta_path(COVERAGE_NAME, data_root=settings.data_root).write_text(
            json.dumps(payload, indent=2) + "\n", encoding="utf-8"
        )
        save_calendar(calendar, settings.data_root)

    bad = [s for s in statuses if s.verdict in BAD]
    unknown = [s for s in statuses if s.verdict == UNKNOWN]
    summary = {
        "rows": len(statuses),
        "sessions": len([s for s in statuses if s.verdict in (OK, *BAD)]),
        "gaps": len(bad),
        "unknown": len(unknown),
    }
    if bad:
        shown = ", ".join(s.day.isoformat() for s in bad[:10])
        more = f" (+{len(bad) - 10} more)" if len(bad) > 10 else ""
        raise HistoryGapError(
            f"{len(bad)} session day(s) missing between {start} and {end}: {shown}{more}"
        )
    return summary


def main(argv: list[str] | None = None) -> int:
    """Entry point; ``--start``/``--end``/``--offline`` are job-specific."""
    argv = list(argv) if argv is not None else sys.argv[1:]
    start = end = None
    offline = False
    rest: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--start" and i + 1 < len(argv):
            start = argv[i + 1]
            i += 2
        elif a.startswith("--start="):
            start = a.split("=", 1)[1]
            i += 1
        elif a == "--end" and i + 1 < len(argv):
            end = argv[i + 1]
            i += 2
        elif a.startswith("--end="):
            end = a.split("=", 1)[1]
            i += 1
        elif a == "--offline":
            offline = True
            i += 1
        else:
            rest.append(a)
            i += 1

    # run_job gates on the run date, so default it to the previous trading day:
    # the Saturday run then gates on Friday's session. An explicit date wins in
    # either form, and T-1 comes from the configured root.
    # See docs/decisions/default-target-date.md.
    if not any(a == "--date" or a.startswith("--date=") for a in rest):
        prev = market_gate.previous_trading_day(market_gate.today_et(),
                                                default_data_root())
        rest = rest + ["--date", prev.isoformat()]

    def main_fn(a, st, log):
        a.start, a.end, a.offline = start, end, offline
        return _main_fn(a, st, log)

    return run_job(JOB, main_fn, rest)  # run_job exits; return is for tests


if __name__ == "__main__":
    sys.exit(main())
