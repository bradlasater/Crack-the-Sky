"""Tests for history_audit: the job that makes a *historical* hole loud.

The whole value of this job is telling a market holiday apart from a gap, so
these assert both directions, and assert that the vendor is only consulted
when the archive cannot answer on its own.
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

import pytest

from ingest import schemas
from ingest.common import landing
from ingest.common.config import Settings
from ingest.common.logging_utils import JsonlLogger
from ingest.jobs import history_audit as ha


def _settings(data_root: Path) -> Settings:
    return Settings(
        massive_api_key="test-key",
        massive_s3_bucket="flatfiles",
        data_root=data_root,
        log_root=data_root / "logs",
    )


def _logger() -> JsonlLogger:
    return JsonlLogger(path=None, echo=False)


def _land(root: Path, day: date, datasets=ha.CLEAN_DATASETS) -> None:
    """Write one non-empty parquet per dataset for ``day``."""
    for ds in datasets:
        rows = [{f.name: None for f in schemas.SCHEMAS[ds]}]
        landing.write_clean(ds, day, rows, job="flatfile_pull", data_root=root)


class _S3:
    """Minimal head_object stub; ``sessions`` are the dates that 200."""

    def __init__(self, sessions: set[str]) -> None:
        self.sessions = sessions
        self.calls: list[str] = []

    def head_object(self, Bucket: str, Key: str):  # noqa: N803 - boto3 kwarg
        from botocore.exceptions import ClientError

        day = Key.rsplit("/", 1)[-1].removesuffix(".csv.gz")
        self.calls.append(day)
        if day in self.sessions:
            return {"ContentLength": 1}
        raise ClientError(
            {"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
            "HeadObject",
        )


# ---------------------------------------------------------------------------
# Candidate days
# ---------------------------------------------------------------------------

def test_candidates_are_weekdays_only() -> None:
    days = ha.candidate_days(date(2023, 1, 13), date(2023, 1, 17))
    assert days == [date(2023, 1, 13), date(2023, 1, 16), date(2023, 1, 17)]


# ---------------------------------------------------------------------------
# Holiday vs gap -- the distinction the job exists to make
# ---------------------------------------------------------------------------

def test_vendor_404_is_a_holiday_not_a_gap(tmp_path: Path) -> None:
    s3 = _S3(sessions=set())
    statuses, calendar = ha.audit_range(
        _settings(tmp_path), date(2023, 1, 16), date(2023, 1, 16),
        _logger(), s3_factory=lambda: s3,
    )
    assert [s.verdict for s in statuses] == [ha.HOLIDAY]
    assert calendar["2023-01-16"] is False


def test_vendor_200_with_no_data_is_a_gap(tmp_path: Path) -> None:
    """The failure mode that went unnoticed for years."""
    s3 = _S3(sessions={"2023-02-15"})
    statuses, calendar = ha.audit_range(
        _settings(tmp_path), date(2023, 2, 15), date(2023, 2, 15),
        _logger(), s3_factory=lambda: s3,
    )
    assert [s.verdict for s in statuses] == [ha.GAP]
    assert calendar["2023-02-15"] is True


def test_partial_day_is_a_gap_without_probing(tmp_path: Path) -> None:
    """Some datasets landed, so the market was open -- no oracle needed.

    A partition holding trades but no bars still returns rows, so this is the
    shape most likely to be mistaken for a healthy day.
    """
    day = date(2023, 5, 10)
    _land(tmp_path, day, datasets=("option_trades",))
    s3 = _S3(sessions=set())
    statuses, _ = ha.audit_range(
        _settings(tmp_path), day, day, _logger(), s3_factory=lambda: s3,
    )
    assert [s.verdict for s in statuses] == [ha.PARTIAL]
    assert statuses[0].missing == ["option_day_bars", "option_minute_bars"]
    assert s3.calls == [], "a partially-landed day must not need the vendor"


def test_complete_day_never_touches_the_vendor(tmp_path: Path) -> None:
    day = date(2023, 5, 10)
    _land(tmp_path, day)
    s3 = _S3(sessions={day.isoformat()})
    statuses, _ = ha.audit_range(
        _settings(tmp_path), day, day, _logger(), s3_factory=lambda: s3,
    )
    assert [s.verdict for s in statuses] == [ha.OK]
    assert s3.calls == []


# ---------------------------------------------------------------------------
# Empty partitions and unreadable files are absence, not presence
# ---------------------------------------------------------------------------

def test_empty_partition_directory_is_not_presence(tmp_path: Path) -> None:
    """--replace moves the old file aside first, so a dir can exist and be empty."""
    day = date(2023, 5, 10)
    for ds in ha.CLEAN_DATASETS:
        (tmp_path / "clean" / ds / f"dt={day.isoformat()}").mkdir(parents=True)
    s3 = _S3(sessions={day.isoformat()})
    statuses, _ = ha.audit_range(
        _settings(tmp_path), day, day, _logger(), s3_factory=lambda: s3,
    )
    assert [s.verdict for s in statuses] == [ha.GAP]


def test_zero_row_parquet_is_not_presence(tmp_path: Path) -> None:
    day = date(2023, 5, 10)
    for ds in ha.CLEAN_DATASETS:
        landing.write_clean(ds, day, [], job="flatfile_pull", data_root=tmp_path)
    s3 = _S3(sessions={day.isoformat()})
    statuses, _ = ha.audit_range(
        _settings(tmp_path), day, day, _logger(), s3_factory=lambda: s3,
    )
    assert [s.verdict for s in statuses] == [ha.GAP]


# ---------------------------------------------------------------------------
# The oracle must not guess
# ---------------------------------------------------------------------------

def test_non_404_error_is_unknown_not_holiday(tmp_path: Path) -> None:
    """A 403 or a network failure must never be recorded as a closed market."""
    from botocore.exceptions import ClientError

    class _Broken:
        def head_object(self, Bucket, Key):  # noqa: N803
            raise ClientError(
                {"Error": {"Code": "403"}, "ResponseMetadata": {"HTTPStatusCode": 403}},
                "HeadObject",
            )

    statuses, calendar = ha.audit_range(
        _settings(tmp_path), date(2023, 2, 15), date(2023, 2, 15),
        _logger(), s3_factory=_Broken,
    )
    assert [s.verdict for s in statuses] == [ha.UNKNOWN]
    assert "2023-02-15" not in calendar, "an ambiguous answer must not be cached"


def test_a_recent_404_is_unknown_and_not_cached(tmp_path: Path, monkeypatch) -> None:
    """A 404 for a recent day may only mean "not published yet".

    Saving it as a holiday would stop the day from ever being asked about
    again, so a later publish would never turn it into a GAP.
    """
    from ingest.common import market_gate

    monkeypatch.setattr(market_gate, "today_et", lambda: date(2026, 9, 16))
    s3 = _S3(sessions=set())
    statuses, calendar = ha.audit_range(
        _settings(tmp_path), date(2026, 9, 10), date(2026, 9, 15),
        _logger(), s3_factory=lambda: s3,
    )
    # 09-10 (6 days old) .. 09-15 (1 day old): every one is too recent.
    assert [s.verdict for s in statuses] == [ha.UNKNOWN] * 4
    assert not any(day.startswith("2026-09-1") for day in calendar)


def test_a_recent_404_is_not_logged_as_closed(tmp_path: Path, monkeypatch) -> None:
    """A log reader must not see session=false for a day reported UNKNOWN."""
    from ingest.common import market_gate

    class _Log:
        def __init__(self) -> None:
            self.events: list[tuple[str, dict]] = []

        def log(self, event: str, **kw) -> None:
            self.events.append((event, kw))

    monkeypatch.setattr(market_gate, "today_et", lambda: date(2026, 9, 16))
    log = _Log()
    ha.audit_range(_settings(tmp_path), date(2026, 9, 15), date(2026, 9, 15),
                   log, s3_factory=lambda: _S3(sessions=set()))
    assert log.events == [("history_probe", {"date": "2026-09-15", "session": None,
                                             "too_recent": True})]


def test_a_404_a_week_old_is_still_a_holiday(tmp_path: Path, monkeypatch) -> None:
    from ingest.common import market_gate

    monkeypatch.setattr(market_gate, "today_et", lambda: date(2026, 9, 16))
    s3 = _S3(sessions=set())
    statuses, calendar = ha.audit_range(
        _settings(tmp_path), date(2026, 9, 8), date(2026, 9, 9),
        _logger(), s3_factory=lambda: s3,
    )
    # 09-08 is 8 days old and 09-09 exactly 7: old enough to trust.
    assert [s.verdict for s in statuses] == [ha.HOLIDAY, ha.HOLIDAY]
    assert calendar["2026-09-08"] is False and calendar["2026-09-09"] is False


def test_a_recent_200_is_still_cached_as_a_session(tmp_path: Path, monkeypatch) -> None:
    """Only the "closed" answer can change later; "open" is final at once."""
    from ingest.common import market_gate

    monkeypatch.setattr(market_gate, "today_et", lambda: date(2026, 9, 16))
    s3 = _S3(sessions={"2026-09-15"})
    statuses, calendar = ha.audit_range(
        _settings(tmp_path), date(2026, 9, 15), date(2026, 9, 15),
        _logger(), s3_factory=lambda: s3,
    )
    assert [s.verdict for s in statuses] == [ha.GAP]
    assert calendar["2026-09-15"] is True


def test_offline_reports_unknown_rather_than_reaching_out(tmp_path: Path) -> None:
    statuses, _ = ha.audit_range(
        _settings(tmp_path), date(2023, 2, 15), date(2023, 2, 15),
        _logger(), offline=True,
    )
    assert [s.verdict for s in statuses] == [ha.UNKNOWN]


# ---------------------------------------------------------------------------
# Calendar cache
# ---------------------------------------------------------------------------

def test_cached_calendar_answers_without_a_second_probe(tmp_path: Path) -> None:
    ha.save_calendar({"2023-01-16": False}, tmp_path)
    s3 = _S3(sessions=set())
    statuses, _ = ha.audit_range(
        _settings(tmp_path), date(2023, 1, 16), date(2023, 1, 16),
        _logger(), s3_factory=lambda: s3,
    )
    assert [s.verdict for s in statuses] == [ha.HOLIDAY]
    assert s3.calls == [], "the cached answer should stand in for the probe"


def test_calendar_round_trips(tmp_path: Path) -> None:
    ha.save_calendar({"2023-01-16": False, "2023-01-17": True}, tmp_path)
    assert ha.load_calendar(tmp_path) == {"2023-01-16": False, "2023-01-17": True}


def test_corrupt_calendar_is_ignored_not_fatal(tmp_path: Path) -> None:
    landing.meta_path(ha.CALENDAR_NAME, data_root=tmp_path).write_text("{oops")
    assert ha.load_calendar(tmp_path) == {}


# ---------------------------------------------------------------------------
# Exit status
# ---------------------------------------------------------------------------

def _args(**kw):
    """Namespace shaped like the one run_job hands to _main_fn."""
    from types import SimpleNamespace

    base = {"date": "2023-02-16", "start": "2023-02-15", "end": "2023-02-15",
            "offline": False, "dry_run": True}
    base.update(kw)
    return SimpleNamespace(**base)


def test_main_fn_raises_on_a_gap_so_the_job_exits_nonzero(tmp_path, monkeypatch) -> None:
    """Healthchecks and CI only ever notice a non-zero exit.

    Driving _main_fn rather than raising the error inline is the whole point:
    if the job stopped raising, an inline test would still pass while the
    monitored run went green straight through a hole in the archive.
    """
    gap = ha.DayStatus(date(2023, 2, 15), ha.GAP,
                       dict.fromkeys(ha.CLEAN_DATASETS, False))
    monkeypatch.setattr(ha, "audit_range", lambda *a, **k: ([gap], {}))
    with pytest.raises(ha.HistoryGapError) as exc:
        ha._main_fn(_args(), _settings(tmp_path), _logger())
    assert "2023-02-15" in str(exc.value)


def test_main_fn_raises_on_a_partial_day_too(tmp_path, monkeypatch) -> None:
    partial = ha.DayStatus(date(2023, 2, 15), ha.PARTIAL,
                           {"option_trades": True, "option_minute_bars": False,
                            "option_day_bars": False})
    monkeypatch.setattr(ha, "audit_range", lambda *a, **k: ([partial], {}))
    with pytest.raises(ha.HistoryGapError):
        ha._main_fn(_args(), _settings(tmp_path), _logger())


def test_main_fn_is_quiet_when_the_archive_is_whole(tmp_path, monkeypatch) -> None:
    """A holiday is not a gap and must not fail the run."""
    days = [
        ha.DayStatus(date(2023, 2, 15), ha.OK, dict.fromkeys(ha.CLEAN_DATASETS, True)),
        ha.DayStatus(date(2023, 2, 20), ha.HOLIDAY,
                     dict.fromkeys(ha.CLEAN_DATASETS, False)),
    ]
    monkeypatch.setattr(ha, "audit_range", lambda *a, **k: (days, {}))
    summary = ha._main_fn(_args(), _settings(tmp_path), _logger())
    assert summary["gaps"] == 0
    assert summary["sessions"] == 1, "a holiday is not a session"


def test_unknown_does_not_fail_the_run(tmp_path, monkeypatch) -> None:
    """An unreachable vendor is reported, not treated as a missing day."""
    unknown = ha.DayStatus(date(2023, 2, 15), ha.UNKNOWN,
                           dict.fromkeys(ha.CLEAN_DATASETS, False))
    monkeypatch.setattr(ha, "audit_range", lambda *a, **k: ([unknown], {}))
    summary = ha._main_fn(_args(), _settings(tmp_path), _logger())
    assert summary["unknown"] == 1 and summary["gaps"] == 0


def test_render_lists_every_problem_day(tmp_path: Path) -> None:
    statuses = [
        ha.DayStatus(date(2023, 2, 15), ha.GAP, dict.fromkeys(ha.CLEAN_DATASETS, False)),
        ha.DayStatus(date(2023, 2, 16), ha.OK, dict.fromkeys(ha.CLEAN_DATASETS, True)),
    ]
    out = ha._render(date(2023, 2, 15), date(2023, 2, 16), statuses)
    assert "OK=1" in out and "GAP=1" in out
    # Only the per-day problem lines, not the header or the counts summary.
    listed = [ln for ln in out.splitlines()
              if re.match(r"^[A-Z]+\s+\d{4}-\d{2}-\d{2}", ln)]
    assert listed == ["GAP      2023-02-15  no data"], \
        "OK days should not clutter the report"


def test_json_payload_records_only_problem_days(tmp_path: Path) -> None:
    day = date(2023, 2, 15)
    s3 = _S3(sessions={day.isoformat()})
    statuses, calendar = ha.audit_range(
        _settings(tmp_path), day, day, _logger(), s3_factory=lambda: s3,
    )
    payload = {
        "days": [
            {"date": s.day.isoformat(), "verdict": s.verdict, "missing": s.missing}
            for s in statuses if s.verdict != ha.OK
        ]
    }
    assert payload["days"] == [{
        "date": "2023-02-15", "verdict": ha.GAP,
        "missing": sorted(ha.CLEAN_DATASETS),
    }]
    assert json.dumps(payload)  # must be serialisable for _meta/


# ---------------------------------------------------------------------------
# main() argv handling
# ---------------------------------------------------------------------------

def test_main_keeps_an_equals_style_date(monkeypatch) -> None:
    """argparse accepts ``--date=X``; a bare "--date" membership test misses
    that form and the appended default would silently override the gate date."""
    seen: dict = {}
    monkeypatch.setattr(ha, "run_job",
                        lambda job, fn, argv: seen.setdefault("argv", argv))
    ha.main(["--date=2023-02-16", "--offline"])
    # --offline is peeled off by main() itself; only --date passes through.
    assert seen["argv"] == ["--date=2023-02-16"]


def test_main_defaults_date_to_the_previous_trading_day(monkeypatch) -> None:
    seen: dict = {}
    monkeypatch.setattr(ha, "run_job",
                        lambda job, fn, argv: seen.setdefault("argv", argv))
    ha.main([])
    assert seen["argv"][0] == "--date"


def test_main_default_date_uses_the_configured_data_root(tmp_path: Path,
                                                        monkeypatch) -> None:
    """A DATA_ROOT that lives only in .env must decide the gate date.

    main() runs before run_job's Settings.load(), so a bare
    previous_trading_day() reads the holiday calendar of /data/massive (or
    whatever the environment says), not the root this box is set up with.
    """
    from ingest.common import market_gate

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

    seen: dict = {}
    monkeypatch.setattr(ha, "run_job",
                        lambda job, fn, argv: seen.setdefault("argv", argv))
    ha.main([])
    assert seen["argv"] == ["--date", "2026-09-04"]


def _parse_via_main(monkeypatch, argv: list[str]) -> dict:
    """The (start, end, offline) main() peels off, and the argv it forwards."""
    seen: dict = {}

    def fake_run_job(job, fn, forwarded):
        from types import SimpleNamespace

        seen["argv"] = forwarded
        fn(SimpleNamespace(), None, None)

    monkeypatch.setattr(ha, "run_job", fake_run_job)
    monkeypatch.setattr(
        ha, "_main_fn",
        lambda a, st, log: seen.update(start=a.start, end=a.end, offline=a.offline),
    )
    ha.main(argv)
    return seen


def test_main_accepts_equals_style_start_and_end(monkeypatch) -> None:
    """argparse accepts ``--flag=value``; the hand-rolled loop must too --
    passing ``--start=X`` through to run_job dies loudly on the shared
    parser's "unrecognized arguments"."""
    seen = _parse_via_main(
        monkeypatch, ["--start=2023-02-15", "--end=2023-02-16", "--offline"]
    )
    assert (seen["start"], seen["end"], seen["offline"]) == \
        ("2023-02-15", "2023-02-16", True)
    # The job-specific flags are peeled off; only the default --date remains.
    assert not any(a.startswith(("--start", "--end", "--offline"))
                   for a in seen["argv"])


def test_main_still_accepts_space_separated_start_and_end(monkeypatch) -> None:
    seen = _parse_via_main(monkeypatch, ["--start", "2023-02-15", "--end", "2023-02-16"])
    assert (seen["start"], seen["end"], seen["offline"]) == \
        ("2023-02-15", "2023-02-16", False)


def test_a_recent_holiday_is_settled_when_a_later_day_has_data(tmp_path: Path,
                                                                monkeypatch) -> None:
    """The weekly Saturday audit must settle a Monday holiday the same week.

    If it waits a week, Sunday's holidays_sync moves the forward holiday
    window past the date, nothing covers it any more, and the pricing
    calendar raises for every span across it (spy_spot and rv_forecast fail
    for five runs). The vendor publishes in date order, so a later day with
    data proves the earlier 404 is a closure, not a late file.
    """
    from ingest.common import market_gate

    monkeypatch.setattr(market_gate, "today_et", lambda: date(2026, 9, 12))  # Sat
    for d in (8, 9, 10, 11):
        _land(tmp_path, date(2026, 9, d))
    s3 = _S3(sessions=set())  # Labor Day, Mon 09-07, is a 404
    statuses, calendar = ha.audit_range(
        _settings(tmp_path), date(2026, 9, 7), date(2026, 9, 11),
        _logger(), s3_factory=lambda: s3,
    )
    assert statuses[0].verdict == ha.HOLIDAY
    assert calendar["2026-09-07"] is False


def test_a_recent_holiday_on_the_vendor_list_is_settled(tmp_path: Path,
                                                         monkeypatch) -> None:
    """A Friday holiday has no later day inside the Saturday audit, but the
    vendor's own holiday list (holidays.json) still names it as closed."""
    from ingest.common import market_gate

    monkeypatch.setattr(market_gate, "today_et", lambda: date(2026, 4, 4))  # Sat
    landing.meta_path("holidays.json", tmp_path).write_text(json.dumps(
        [{"date": "2026-04-03", "exchange": "NYSE", "status": "closed"}]))
    for d in (30, 31):
        _land(tmp_path, date(2026, 3, d))
    for d in (1, 2):
        _land(tmp_path, date(2026, 4, d))
    s3 = _S3(sessions=set())  # Good Friday, 04-03, is a 404
    statuses, calendar = ha.audit_range(
        _settings(tmp_path), date(2026, 3, 30), date(2026, 4, 3),
        _logger(), s3_factory=lambda: s3,
    )
    assert statuses[-1].verdict == ha.HOLIDAY
    assert calendar["2026-04-03"] is False


def test_the_saturday_audit_reaches_a_friday_holiday(tmp_path: Path, monkeypatch) -> None:
    """The default range must include it, not stop at Thursday's session.

    Christmas 2026 was a Friday. The audit stopped at the 24th, Sunday's
    holidays_sync moved the forward window past the 25th, and rv_forecast
    then failed on a date that no source covered.
    """
    from types import SimpleNamespace

    from ingest.common import market_gate
    from pricing.calendar import load_session_calendar

    closed = [{"date": d, "exchange": "NYSE", "status": "closed"}
              for d in ("2026-12-25", "2027-01-01")]
    holidays = landing.meta_path("holidays.json", tmp_path)
    holidays.write_text(json.dumps(closed), encoding="utf-8")
    monkeypatch.setattr(market_gate, "today_et", lambda: date(2026, 12, 26))  # Sat
    monkeypatch.setattr("ingest.common.s3.s3_client", lambda _s: _S3(sessions=set()))
    for d in (21, 22, 23, 24):
        _land(tmp_path, date(2026, 12, d))
    ha._main_fn(SimpleNamespace(start="2026-12-21", end=None, offline=False, dry_run=False),
                _settings(tmp_path), _logger())

    # Sunday's sync: a new download date, and a list without Christmas.
    (tmp_path / "raw" / "holidays" / "dt=2026-12-27").mkdir(parents=True)
    holidays.write_text(json.dumps(closed[1:]), encoding="utf-8")
    assert load_session_calendar(tmp_path).sessions_between(
        date(2026, 12, 24), date(2026, 12, 28)) == 1
