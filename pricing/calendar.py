"""Session calendar: is a date a trading session, and how many sessions apart.

Unions the two calendar files under ``_meta``:

* ``trading_days.json`` (``ingest.jobs.history_audit``) is vendor-attested but
  purely historical: nothing after the last audit.
* ``holidays.json`` (``ingest.jobs.holidays_sync``) names upcoming closures.
  It also keeps some past ones, but not all, so nothing behind its fetch counts.

Attested history answers where it exists, weekday-minus-holidays across the
forward window, and :class:`CalendarRangeError` is raised outside both. The
raise is the point: a wrong session count shifts every IV and theta the same
way, and every number stays plausible.

The forward window opens on the day ``holidays_sync`` last ran, read from the
newest ``raw/holidays/dt=`` partition, *not* on its first record: past
holidays on the list are incomplete. Weekends are settled before either source
is consulted. See docs/decisions/session-calendar-sources.md.

Session *counts* are all this module produces. Turning a count into a year
fraction is the caller's business.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from ingest.common.market_gate import (
    is_weekday,
    load_calendar,
    load_early_closes,
    load_holidays,
)

RAW_HOLIDAYS_DATASET = "holidays"

# The NYSE half-day close, ET. Fixed here because ``load_early_closes`` keeps
# only the dates; every early close the vendor has sent ends at 13:00. The
# 09:30 open does not move, so an AM settlement is never affected.
EARLY_CLOSE_ET: tuple[int, int] = (13, 0)


class CalendarError(Exception):
    """Base for session-calendar failures."""


class CalendarRangeError(CalendarError):
    """A date no source attests to. Never answered with a guess."""


class CalendarSourceError(CalendarError):
    """The on-disk calendar sources are missing or unusable."""


@dataclass(frozen=True, slots=True)
class SessionCalendar:
    """Sessions from attested history plus a bounded forward window.

    ``sessions`` is the attested ``{date: was_a_session}`` map. ``holidays``
    and ``early_closes`` are the vendor's upcoming closures, which apply only
    within ``[forward_from, forward_through]`` -- respectively the day the
    holiday list was fetched and its last record. Nothing outside attested
    history and that window is answerable.
    """

    sessions: Mapping[date, bool]
    holidays: frozenset[date]
    early_closes: frozenset[date]
    forward_from: date
    forward_through: date

    def is_session(self, d: date) -> bool:
        """True when ``d`` is a trading session. Raises if nothing attests to it."""
        if not is_weekday(d):
            return False
        attested = self.sessions.get(d)
        if attested is not None:
            return attested
        if self.forward_from <= d <= self.forward_through:
            return d not in self.holidays
        raise CalendarRangeError(
            f"{d} is not covered: attested history holds "
            f"{self._attested_span()} and the holiday window runs "
            f"{self.forward_from}..{self.forward_through}"
        )

    def is_early_close(self, d: date) -> bool:
        """True when ``d`` is a session that closes early (13:00 ET).

        Only answerable inside the holiday window. ``trading_days.json``
        records whether a past date was a session, not how long it ran, so
        early closes before the window are recorded nowhere in the archive
        and this raises rather than reporting a half day as a full one.
        """
        if not self.forward_from <= d <= self.forward_through:
            raise CalendarRangeError(
                f"{d} is outside the holiday window "
                f"{self.forward_from}..{self.forward_through}; early closes "
                "before it are not recorded anywhere in the archive"
            )
        return self.is_session(d) and d in self.early_closes

    def sessions_between(self, start: date, end: date) -> int:
        """Sessions in the half-open interval ``(start, end]``.

        A same-day expiry counts zero sessions, and each session is counted
        once when intervals are chained. For an expiry that settles at the
        open, ``pricing.daycount`` passes the day before expiry as ``end``.
        Raises if any date in the interval is uncovered.
        """
        if end < start:
            raise ValueError(f"end {end} precedes start {start}")
        count = 0
        d = start + timedelta(days=1)
        while d <= end:
            if self.is_session(d):
                count += 1
            d += timedelta(days=1)
        return count

    def _attested_span(self) -> str:
        if not self.sessions:
            return "nothing"
        return f"{min(self.sessions)}..{max(self.sessions)}"


def _default_data_root() -> Path:
    return Path(os.environ.get("DATA_ROOT", "/data/massive"))


def _newest_raw_partition(
    dataset: str, data_root: str | os.PathLike[str] | None = None
) -> date | None:
    """Latest ``dt=`` partition under ``raw/{dataset}``, or None if there is none."""
    root = (Path(data_root) if data_root is not None else _default_data_root())
    try:
        entries = list((root / "raw" / dataset).iterdir())
    except OSError:
        return None
    newest: date | None = None
    for path in entries:
        if not path.name.startswith("dt="):
            continue
        try:
            day = date.fromisoformat(path.name[3:])
        except ValueError:
            continue
        if newest is None or day > newest:
            newest = day
    return newest


def load_session_calendar(
    data_root: str | os.PathLike[str] | None = None,
) -> SessionCalendar:
    """Build the calendar from ``_meta`` and the raw holidays landing zone."""
    sessions: dict[date, bool] = {}
    for key, was_session in load_calendar(data_root).items():
        try:
            sessions[date.fromisoformat(key)] = was_session
        except ValueError:
            # An unparseable key names no date, so dropping it loses no
            # coverage. A *missing* date is different: asking about it raises.
            continue

    holidays = load_holidays(data_root)
    early_closes = load_early_closes(data_root)
    forward_through = max(holidays | early_closes, default=None)
    if forward_through is None:
        raise CalendarSourceError(
            "no holiday records under _meta/holidays.json; the forward window "
            "cannot be bounded (is holidays_sync running?)"
        )

    forward_from = _newest_raw_partition(RAW_HOLIDAYS_DATASET, data_root)
    if forward_from is None:
        raise CalendarSourceError(
            f"no raw/{RAW_HOLIDAYS_DATASET}/dt= partition, so the date the "
            "holiday list was fetched is unknown; without it a closure that "
            "has dropped off the upcoming window would read as a session"
        )

    return SessionCalendar(
        sessions=sessions,
        holidays=frozenset(holidays),
        early_closes=frozenset(early_closes),
        forward_from=forward_from,
        forward_through=forward_through,
    )
