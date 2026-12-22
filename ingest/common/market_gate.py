"""US market calendar gate: ET clock, holiday cache, trading-day checks.

Holiday data lives at ``{DATA_ROOT}/_meta/holidays.json`` (maintained by the
``holidays_sync`` job from ``/v1/marketstatus/upcoming``). The file is a JSON
array of records like::

    {"date": "2026-11-26", "exchange": "NYSE", "name": "Thanksgiving",
     "status": "closed"}
    {"date": "2026-11-27", ..., "status": "early-close", "early_close": true,
     "close": "2026-11-27T18:00:00.000Z"}

Records carry ``status`` (``"closed"`` / ``"early-close"``) and optionally an
explicit ``early_close`` boolean; both spellings are honoured. When the file
is missing the gate fails *open* on weekdays (weekends are always closed).

All ``data_root`` parameters default to the ``DATA_ROOT`` environment
variable (``/data/massive`` if unset), so callers can use them without
passing a root.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo(os.environ.get("TZ_NAME", "America/New_York"))

REGULAR_CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)

# The two calendar files under _meta, and the only two the repo has. They look
# alike and answer opposite questions: holidays.json is the vendor's *upcoming*
# window (forward, partial), trading_days.json is history_audit's accumulated
# record of which past dates the vendor published a flat file for (backward,
# attested). pricing.calendar is what unions them.
HOLIDAYS_NAME = "holidays.json"
CALENDAR_NAME = "trading_days.json"

# Capture has to outlive the close by two independent margins, so the buffer
# is derived from them rather than picked. A flat "close + 20" looked generous
# and silently truncated every session:
#
#   +15  options keep trading to 16:15 ET, past the 16:00 equity close
#   +15  wss://delayed.massive.com is a 15-minute delayed feed
#   + 1  a minute bar is only delivered once its own window has closed
#   + 4  margin for delivery jitter
#
# Measured 2026-09-01..03: bars arrived a constant 962.7s after their window
# start -- exactly the 15-minute delay plus the 60s bar. Under close+20 the
# last bar ever captured therefore started at 16:03, and 16:04-16:15 were
# dropped every day: 6,927 SPY/SPX/VIX rows on 2026-09-02 alone, 63% of that
# session's reconcile delta. Flat files carry the same bars, so this was lost
# convenience rather than lost data -- but reconcile reported it as generic
# drift, which is the expensive part.
OPTION_CLOSE_LAG = timedelta(minutes=15)
WS_FEED_DELAY = timedelta(minutes=15)
WS_BAR_WINDOW = timedelta(minutes=1)
WS_DELIVERY_MARGIN = timedelta(minutes=4)
OPTION_CAPTURE_BUFFER = (
    OPTION_CLOSE_LAG + WS_FEED_DELAY + WS_BAR_WINDOW + WS_DELIVERY_MARGIN
)

# Cache of parsed holidays.json keyed by resolved file path, carrying the
# mtime it was read at. holidays_sync rewrites the file atomically, and a
# session-long process (the websocket capture runs all day) would otherwise
# gate on the calendar it started with.
_holiday_cache: dict[Path, tuple[int | None, list[dict]]] = {}


def _default_data_root() -> Path:
    return Path(os.environ.get("DATA_ROOT", "/data/massive"))


def now_et() -> datetime:
    """Current time in America/New_York (or ``TZ_NAME``)."""
    return datetime.now(ET)


def today_et() -> date:
    """Today's date on the ET clock."""
    return now_et().date()


def is_weekday(d: date) -> bool:
    """True when ``d`` is a Monday-Friday."""
    return d.weekday() < 5


def _meta_file(name: str, data_root: str | os.PathLike[str] | None) -> Path:
    root = Path(data_root) if data_root is not None else _default_data_root()
    return root / "_meta" / name


def _holidays_file(data_root: str | os.PathLike[str] | None) -> Path:
    return _meta_file(HOLIDAYS_NAME, data_root)


def _load_records(data_root: str | os.PathLike[str] | None = None) -> list[dict]:
    """Read and cache the raw holiday records from _meta/holidays.json.

    The cache is invalidated on mtime change, so a mid-run rewrite by
    holidays_sync is picked up on the next call. A missing file caches as
    empty (fail-open) and starts answering the moment the file appears.
    """
    path = _holidays_file(data_root)
    try:
        mtime: int | None = path.stat().st_mtime_ns
    except OSError:
        mtime = None
    cached = _holiday_cache.get(path)
    if cached is None or cached[0] != mtime:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            data = []
        if isinstance(data, dict):  # tolerate {"holidays": [...]} wrappers
            data = data.get("holidays", [])
        records = [r for r in data if isinstance(r, dict) and r.get("date")]
        _holiday_cache[path] = (mtime, records)
    return _holiday_cache[path][1]


def load_holidays(data_root: str | os.PathLike[str] | None = None) -> set[date]:
    """Dates on which the market is fully closed (from _meta/holidays.json)."""
    out: set[date] = set()
    for rec in _load_records(data_root):
        if str(rec.get("status", "")).lower() == "closed":
            out.add(date.fromisoformat(rec["date"]))
    return out


def load_early_closes(data_root: str | os.PathLike[str] | None = None) -> set[date]:
    """Dates with a 13:00 ET early close (status ``early-close`` or flag)."""
    out: set[date] = set()
    for rec in _load_records(data_root):
        status = str(rec.get("status", "")).lower().replace("_", "-")
        if status == "early-close" or rec.get("early_close"):
            out.add(date.fromisoformat(rec["date"]))
    return out


def load_calendar(data_root: str | os.PathLike[str] | None = None) -> dict[str, bool]:
    """Cached ``{date: was_a_session}`` answers from previous history audits.

    Written by ``ingest.jobs.history_audit``; it lives here rather than in the
    job because ``pricing`` and ``scripts/build_*`` read it too, and importing
    a job module to reach a file loader inverts the layering.
    """
    path = _meta_file(CALENDAR_NAME, data_root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: bool(v) for k, v in data.items()} if isinstance(data, dict) else {}


def save_calendar(
    calendar: dict[str, bool], data_root: str | os.PathLike[str] | None = None
) -> Path:
    """Persist the verified trading-day calendar, newest answers included."""
    path = _meta_file(CALENDAR_NAME, data_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    # pricing.calendar reads this file. Writing it in place would leave broken
    # JSON after a crash mid-write, so write a temp file in the same folder and
    # swap it in with one rename.
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(dict(sorted(calendar.items())), indent=2) + "\n",
                       encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def is_trading_day(d: date, data_root: str | os.PathLike[str] | None = None) -> bool:
    """True when the market is open at all on ``d`` (weekday, not a holiday)."""
    return is_weekday(d) and d not in load_holidays(data_root)


def require_trading_day(
    d: date | None = None,
    force: bool = False,
    data_root: str | os.PathLike[str] | None = None,
) -> None:
    """Exit quietly (code 0) when ``d`` is not a trading day, unless forced.

    Cron schedules jobs on weekdays; holidays are skipped here without noise.
    """
    d = d or today_et()
    if force:
        return
    if not is_trading_day(d, data_root):
        sys.exit(0)


def previous_trading_day(
    ref: date, data_root: str | os.PathLike[str] | None = None
) -> date:
    """Most recent trading day strictly before ``ref`` (weekends/holidays skipped)."""
    d = ref - timedelta(days=1)
    while not is_trading_day(d, data_root):
        d -= timedelta(days=1)
    return d


def market_close_et(d: date, data_root: str | os.PathLike[str] | None = None) -> datetime:
    """Market close instant (ET) for ``d``: 13:00 on early closes, else 16:00."""
    close_t = EARLY_CLOSE if d in load_early_closes(data_root) else REGULAR_CLOSE
    return datetime.combine(d, close_t, tzinfo=ET)


def option_capture_end_et(d: date, data_root: str | os.PathLike[str] | None = None) -> datetime:
    """End of option-data capture for ``d``: close + :data:`OPTION_CAPTURE_BUFFER`.

    35 minutes, so the deadline reaches the *delivery* of the last option bar
    rather than its timestamp: 16:15 options close, plus the delayed feed's
    15 minutes, plus the bar window. See the constant for the measurement.
    """
    return market_close_et(d, data_root) + OPTION_CAPTURE_BUFFER
