"""Tests for the concurrent trades poll and its cursor handling.

Cursors are the resume state: if concurrent workers corrupt or lose them, the
next run silently re-fetches or (worse) skips trades. These lock down the
merge semantics without touching the network.
"""

from __future__ import annotations

import argparse
import json
import threading
from pathlib import Path

import pytest

from ingest.common import landing
from ingest.common.config import Settings
from ingest.common.logging_utils import JsonlLogger
from ingest.jobs import trades_watchlist as job


def _settings(data_root: Path) -> Settings:
    return Settings(
        massive_api_key="test-key",
        data_root=data_root,
        log_root=data_root / "logs",
    )


class _FakeClient:
    """Stands in for MassiveClient.paginate, with a per-ticker trade tape."""

    def __init__(self, tape: dict[str, list[dict]]) -> None:
        self.tape = tape
        self.seen: list[tuple[str, int | None]] = []
        self._lock = threading.Lock()

    def paginate(self, path, params=None, limit=1000):
        ticker = path.rsplit("/", 1)[-1]
        gte = (params or {}).get("timestamp.gte")
        with self._lock:
            self.seen.append((ticker, gte))
        for trade in self.tape.get(ticker, []):
            if gte is None or trade["sip_timestamp"] >= gte:
                yield trade


def _trade(ts: int, price: float = 1.0) -> dict:
    return {"sip_timestamp": ts, "price": price, "size": 1, "exchange": 300,
            "conditions": [209], "correction": 0, "id": str(ts),
            "sequence_number": ts}


# ---------------------------------------------------------------------------
# Single-ticker poll
# ---------------------------------------------------------------------------

def test_poll_ticker_returns_max_timestamp() -> None:
    client = _FakeClient({"O:SPY1": [_trade(10), _trade(30), _trade(20)]})
    name, raw, records, max_ts = job._poll_ticker(client, "O:SPY1", None)
    assert name == "O:SPY1"
    assert len(raw) == len(records) == 3
    assert max_ts == 30
    assert all(r["src"] == "rest" for r in records)


def test_poll_ticker_resumes_past_the_cursor() -> None:
    client = _FakeClient({"O:SPY1": [_trade(10), _trade(20), _trade(30)]})
    _name, _raw, records, max_ts = job._poll_ticker(client, "O:SPY1", 20)
    # cursor+1 is requested, so the trade AT the cursor is not re-fetched.
    assert client.seen == [("O:SPY1", 21)]
    assert [r["sip_timestamp_ns"] for r in records] == [30]
    assert max_ts == 30


def test_poll_ticker_keeps_cursor_when_no_new_trades() -> None:
    client = _FakeClient({"O:SPY1": []})
    _name, _raw, records, max_ts = job._poll_ticker(client, "O:SPY1", 99)
    assert records == []
    assert max_ts == 99, "an empty poll must not rewind the cursor"


def test_trade_record_json_encodes_conditions() -> None:
    rec = job._trade_record("O:SPY1", _trade(10))
    assert json.loads(rec["conditions"]) == [209]


# ---------------------------------------------------------------------------
# Cursor persistence
# ---------------------------------------------------------------------------

def test_cursor_roundtrip_uses_configured_data_root(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    job._save_cursors(settings, {"O:SPY1": 10, "O:SPX1": 20})
    assert (tmp_path / "_meta" / job.CURSOR_NAME).is_file()
    assert job._load_cursors(settings) == {"O:SPY1": 10, "O:SPX1": 20}


def test_load_cursors_tolerates_corruption(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    landing.meta_path(job.CURSOR_NAME, data_root=tmp_path).write_text(
        "{not json", encoding="utf-8"
    )
    assert job._load_cursors(settings) == {}


def test_load_cursors_tolerates_wrong_json_shape(tmp_path: Path) -> None:
    """Valid JSON that is not an object must not crash the job every run."""
    settings = _settings(tmp_path)
    landing.meta_path(job.CURSOR_NAME, data_root=tmp_path).write_text(
        '["O:SPY1"]', encoding="utf-8"
    )
    assert job._load_cursors(settings) == {}


def test_load_cursors_drops_non_integer_values(tmp_path: Path) -> None:
    """Bad entries are dropped (re-poll, duplicates at worst); good ones keep."""
    settings = _settings(tmp_path)
    landing.meta_path(job.CURSOR_NAME, data_root=tmp_path).write_text(
        json.dumps({"O:SPY1": 10, "O:SPY2": "not-a-ts", "O:SPY3": None}),
        encoding="utf-8",
    )
    assert job._load_cursors(settings) == {"O:SPY1": 10}


def test_load_cursors_drops_floats_and_bools(tmp_path: Path) -> None:
    """A cursor must be a real JSON integer; floats (even integral ones) and
    booleans (ints in Python) are dropped, not coerced."""
    settings = _settings(tmp_path)
    landing.meta_path(job.CURSOR_NAME, data_root=tmp_path).write_text(
        '{"O:SPY1": 10, "O:SPY2": 10.0, "O:SPY3": 1.5, "O:SPY4": true, "O:SPY5": false}',
        encoding="utf-8",
    )
    assert job._load_cursors(settings) == {"O:SPY1": 10}


def test_load_cursors_drops_huge_exponent_without_raising(tmp_path: Path) -> None:
    """1e1000 parses to inf; int(inf) would raise OverflowError and brick
    every run -- the entry must be dropped instead."""
    settings = _settings(tmp_path)
    landing.meta_path(job.CURSOR_NAME, data_root=tmp_path).write_text(
        '{"O:SPY1": 10, "O:SPY2": 1e1000}',
        encoding="utf-8",
    )
    assert job._load_cursors(settings) == {"O:SPY1": 10}


# ---------------------------------------------------------------------------
# Concurrent merge
# ---------------------------------------------------------------------------

def test_concurrent_merge_keeps_every_ticker_cursor() -> None:
    """Every worker's cursor must survive; none may be lost to a race."""
    tickers = [f"O:SPY{i}" for i in range(200)]
    tape = {t: [_trade(1000 + i)] for i, t in enumerate(tickers)}
    client = _FakeClient(tape)

    cursors: dict[str, int] = {}
    records: list[dict] = []
    lock = threading.Lock()

    def work(ticker: str) -> None:
        name, _raw, recs, max_ts = job._poll_ticker(client, ticker, cursors.get(ticker))
        with lock:
            records.extend(recs)
            if max_ts is not None:
                cursors[name] = max_ts

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(work, tickers))

    assert len(cursors) == len(tickers)
    assert len(records) == len(tickers)
    for i, t in enumerate(tickers):
        assert cursors[t] == 1000 + i


def test_one_failing_ticker_does_not_lose_the_others() -> None:
    """A single bad ticker must not abort the run or drop good results."""
    class _Flaky(_FakeClient):
        def paginate(self, path, params=None, limit=1000):
            if path.endswith("BOOM"):
                raise RuntimeError("upstream exploded")
            yield from super().paginate(path, params, limit)

    client = _Flaky({"O:SPY1": [_trade(5)], "O:SPY2": [_trade(7)]})
    cursors: dict[str, int] = {}
    errors: list[dict] = []
    lock = threading.Lock()

    def work(ticker: str) -> None:
        try:
            name, _raw, _recs, max_ts = job._poll_ticker(client, ticker, cursors.get(ticker))
        except Exception as exc:  # noqa: BLE001 - mirrors the job's guard
            with lock:
                errors.append({"ticker": ticker, "error": str(exc)})
            return
        with lock:
            if max_ts is not None:
                cursors[name] = max_ts

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(work, ["O:SPY1", "BOOM", "O:SPY2"]))

    assert len(errors) == 1
    assert cursors == {"O:SPY1": 5, "O:SPY2": 7}


# ---------------------------------------------------------------------------
# Adaptive backoff
#
# The watchlist is ~9,100 tickers but a median slot has trades in ~850 of
# them, so the job spent 248s of a 300s slot on requests that returned
# nothing. Backoff skips persistently silent tickers. The property that makes
# that safe -- skipping never drops a trade, because the cursor is untouched
# -- is what most of these tests are actually about.
# ---------------------------------------------------------------------------

def test_backoff_ladder_is_linear_to_the_cap() -> None:
    # A ticker that just traded, or has been quiet once, is polled next slot.
    assert job._next_due(0, 10) == [0, 11]
    assert job._next_due(1, 10) == [1, 11]
    # Then the gap widens with the silence, capped so nothing is ever
    # forgotten for longer than BACKOFF_MAX slots.
    assert job._next_due(2, 10) == [2, 12]
    assert job._next_due(3, 10) == [3, 13]
    assert job._next_due(99, 10) == [99, 10 + job.BACKOFF_MAX]


def test_unknown_tickers_are_always_polled() -> None:
    """A new contract in the watchlist must not inherit anyone's silence."""
    state = {"O:OLD": [5, 100]}
    due = job._due_tickers(["O:OLD", "O:NEW"], run_index=1, state=state)
    assert due == ["O:NEW"]


def test_due_tickers_polls_when_the_slot_arrives() -> None:
    state = {"O:A": [3, 12], "O:B": [3, 13]}
    assert job._due_tickers(["O:A", "O:B"], 12, state) == ["O:A"]
    assert job._due_tickers(["O:A", "O:B"], 13, state) == ["O:A", "O:B"]


def test_poll_state_round_trips(tmp_path: Path) -> None:
    from datetime import date

    s = _settings(tmp_path)
    day = date(2026, 9, 4)
    job._save_poll_state(s, day, 7, {"O:SPY1": [2, 9]})
    assert job._load_poll_state(s, day) == (7, {"O:SPY1": [2, 9]})


def test_poll_state_from_another_session_is_discarded(tmp_path: Path) -> None:
    """The open is the worst possible moment to inherit yesterday's silence."""
    from datetime import date

    s = _settings(tmp_path)
    job._save_poll_state(s, date(2026, 9, 3), 80, {"O:SPY1": [9, 84]})
    assert job._load_poll_state(s, date(2026, 9, 4)) == (0, {})


def test_corrupt_poll_state_polls_everything(tmp_path: Path) -> None:
    """This file is an optimisation hint; its failure mode must be more work."""
    from datetime import date

    s = _settings(tmp_path)
    landing.meta_path(job.POLL_STATE_NAME, data_root=tmp_path).write_text(
        "{not json", encoding="utf-8"
    )
    run, state = job._load_poll_state(s, date(2026, 9, 4))
    assert (run, state) == (0, {})
    assert job._due_tickers(["O:A", "O:B"], run + 1, state) == ["O:A", "O:B"]


def test_missing_poll_state_polls_everything(tmp_path: Path) -> None:
    from datetime import date

    s = _settings(tmp_path)
    assert job._load_poll_state(s, date(2026, 9, 4)) == (0, {})


def _midsession(hour: int = 11, minute: int = 0):
    """A datetime inside the session, before the closing sweep threshold."""
    from datetime import datetime

    from ingest.common import market_gate

    return datetime(2026, 9, 4, hour, minute, tzinfo=market_gate.ET)


def _run_slot(monkeypatch, settings, tape: dict[str, list[dict]], tickers: list[str],
              now=None):
    """Run one full _main_fn slot against a fake tape; return (result, polled).

    The clock is pinned: these tests are about the ladder, and a suite that
    behaves differently when CI happens to run after 16:25 ET is worse than
    useless.
    """
    import argparse

    from ingest.common.logging_utils import JsonlLogger

    monkeypatch.setattr(job, "_now_et", lambda: now or _midsession())
    client = _FakeClient(tape)
    monkeypatch.setattr(
        job, "compute_watchlist", lambda *a, **k: [{"ticker": t} for t in tickers]
    )
    monkeypatch.setattr(job, "MassiveClient", lambda *a, **k: client)
    args = argparse.Namespace(
        date="2026-09-04", limit=None, dry_run=False, force=True, underlying=None
    )
    result = job._main_fn(args, settings, JsonlLogger(path=None, echo=False))
    return result, [t for t, _ in client.seen]


def test_silent_tickers_are_skipped_after_the_ladder_ramps(monkeypatch, tmp_path) -> None:
    """The whole point: stop spending the slot on tickers with nothing to say."""
    s = _settings(tmp_path)
    tickers = ["O:HOT", "O:COLD"]
    # O:HOT trades every slot; O:COLD never does.
    tape = {"O:HOT": [_trade(1)], "O:COLD": []}

    polled_per_slot = []
    for slot in range(6):
        tape["O:HOT"] = [_trade(slot + 1)]
        _res, polled = _run_slot(monkeypatch, s, tape, tickers)
        polled_per_slot.append(sorted(polled))

    # The hot ticker is polled in every single slot.
    assert all("O:HOT" in p for p in polled_per_slot)
    # The cold one ramps out: polled at first, then progressively skipped.
    cold = [("O:COLD" in p) for p in polled_per_slot]
    assert cold[0] is True
    assert cold.count(False) >= 2, f"cold ticker never backed off: {cold}"


def test_backoff_delays_a_trade_but_never_drops_it(monkeypatch, tmp_path) -> None:
    """The safety property the whole design rests on.

    A skipped poll does not advance the cursor, so when the ticker is finally
    polled it still asks for everything since the last trade actually seen.
    """
    s = _settings(tmp_path)
    tickers = ["O:QUIET"]
    tape: dict[str, list[dict]] = {"O:QUIET": []}

    # Several empty slots drive O:QUIET down the ladder.
    for _ in range(5):
        _run_slot(monkeypatch, s, tape, tickers)

    # It now trades while backed off.
    tape["O:QUIET"] = [_trade(4242)]
    seen_rows = 0
    for _ in range(job.BACKOFF_MAX + 1):
        res, _polled = _run_slot(monkeypatch, s, tape, tickers)
        seen_rows += res["rows"]

    # Delayed by at most the cap, but delivered -- and the cursor advanced.
    assert seen_rows == 1, "a trade was dropped by backoff"
    cursors = json.loads(
        landing.meta_path(job.CURSOR_NAME, data_root=tmp_path).read_text()
    )
    assert cursors["O:QUIET"] == 4242


def test_disabling_backoff_polls_everything(monkeypatch, tmp_path) -> None:
    """TRADES_BACKOFF_MAX=1 must restore the pre-2026-09 behaviour exactly."""
    monkeypatch.setattr(job, "BACKOFF_MAX", 1)
    s = _settings(tmp_path)
    tickers = ["O:A", "O:B", "O:C"]
    for _ in range(5):
        _res, polled = _run_slot(monkeypatch, s, {}, tickers)
        assert sorted(polled) == tickers


def test_state_prunes_tickers_that_left_the_watchlist(monkeypatch, tmp_path) -> None:
    from datetime import date

    s = _settings(tmp_path)
    _run_slot(monkeypatch, s, {}, ["O:A", "O:B"])
    _run_slot(monkeypatch, s, {}, ["O:A"])
    _run, state = job._load_poll_state(s, date(2026, 9, 4))
    assert set(state) == {"O:A"}


def test_cursors_prune_tickers_that_left_the_watchlist(monkeypatch, tmp_path) -> None:
    """trades_cursor.json must shrink when a contract rotates off, or it
    grows by every ticker ever watched and never lets go."""
    s = _settings(tmp_path)
    tape = {"O:A": [_trade(1)], "O:B": [_trade(2)]}
    _run_slot(monkeypatch, s, tape, ["O:A", "O:B"])
    assert set(job._load_cursors(s)) == {"O:A", "O:B"}

    _run_slot(monkeypatch, s, tape, ["O:A"])
    assert job._load_cursors(s) == {"O:A": 1}


def test_a_pruned_cursor_repolls_history_but_never_gaps(monkeypatch, tmp_path) -> None:
    """The cost of pruning: a contract that rotates back on re-fetches from
    scratch -- duplicates, not gaps, because the cursor only moved forward."""
    s = _settings(tmp_path)
    tape = {"O:B": [_trade(2), _trade(3)]}
    _run_slot(monkeypatch, s, tape, ["O:B"])
    _run_slot(monkeypatch, s, tape, ["O:A"])  # O:B rotates off, cursor pruned
    assert job._load_cursors(s) == {}

    res, _polled = _run_slot(monkeypatch, s, tape, ["O:B"])
    assert res["rows"] == 2, "the re-poll restarted from the whole history"
    assert job._load_cursors(s) == {"O:B": 3}


def test_limited_run_does_not_prune_cursors(monkeypatch, tmp_path) -> None:
    """--limit truncates `tickers`, so pruning against it would wipe the
    cursors of every contract the smoke test never looked at."""
    import argparse

    from ingest.common.logging_utils import JsonlLogger

    s = _settings(tmp_path)
    tape = {"O:A": [_trade(1)], "O:B": [_trade(2)]}
    _run_slot(monkeypatch, s, tape, ["O:A", "O:B"])
    assert set(job._load_cursors(s)) == {"O:A", "O:B"}

    monkeypatch.setattr(job, "_now_et", _midsession)
    monkeypatch.setattr(
        job, "compute_watchlist", lambda *a, **k: [{"ticker": "O:A"}, {"ticker": "O:B"}]
    )
    monkeypatch.setattr(job, "MassiveClient", lambda *a, **k: _FakeClient(tape))
    job._main_fn(
        argparse.Namespace(date="2026-09-04", limit=1, dry_run=False,
                           force=True, underlying=None),
        s, JsonlLogger(path=None, echo=False),
    )
    assert set(job._load_cursors(s)) == {"O:A", "O:B"}, "a --limit run pruned cursors"


def test_failed_polls_are_retried_next_slot_not_treated_as_silence(
    monkeypatch, tmp_path
) -> None:
    """An upstream error is not evidence that a ticker has nothing to say."""
    import argparse

    from ingest.common.logging_utils import JsonlLogger

    class _Boom(_FakeClient):
        def paginate(self, path, params=None, limit=1000):
            ticker = path.rsplit("/", 1)[-1]
            self.seen.append((ticker, None))
            if ticker == "O:ERR":
                raise RuntimeError("upstream exploded")
            yield from super().paginate(path, params, limit)

    s = _settings(tmp_path)
    monkeypatch.setattr(job, "_now_et", _midsession)
    # O:LIVE prints a new trade every slot, so it is always due. Without it,
    # slots where O:OK has backed off poll only O:ERR, and a slot whose every
    # poll failed is an outage that rightly fails the run (see
    # test_run_fails_when_every_due_ticker_errors).
    monkeypatch.setattr(
        job,
        "compute_watchlist",
        lambda *a, **k: [{"ticker": "O:ERR"}, {"ticker": "O:LIVE"}, {"ticker": "O:OK"}],
    )
    args = argparse.Namespace(
        date="2026-09-04", limit=None, dry_run=False, force=True, underlying=None
    )
    for slot in range(4):
        client = _Boom({"O:OK": [], "O:LIVE": [_trade(slot + 1)]})
        # Bind per-iteration: a bare closure over `client` is B023, and the
        # late-binding it warns about is exactly what would break this loop.
        monkeypatch.setattr(job, "MassiveClient", lambda *a, _c=client, **k: _c)
        res = job._main_fn(args, s, JsonlLogger(path=None, echo=False))
        assert any(ticker == "O:ERR" for ticker, _ in client.seen), (
            "an erroring ticker was backed off"
        )
        assert res["errors"] == 1


def test_closing_run_sweeps_every_ticker_regardless_of_backoff(
    monkeypatch, tmp_path
) -> None:
    """Backoff must not leave a quiet ticker unpolled at the close.

    dt= partitions by fetch date, so a ticker that falls due after the final
    16:30 slot would have its closing trades written into the *next* session's
    partition. The closing sweep is what keeps backoff from making that worse.
    """
    s = _settings(tmp_path)
    tickers = ["O:HOT", "O:COLD"]
    tape = {"O:HOT": [_trade(1)], "O:COLD": []}

    # Ride the ladder down mid-session until O:COLD is genuinely being skipped.
    skipped_at_least_once = False
    for slot in range(6):
        tape["O:HOT"] = [_trade(slot + 1)]
        _res, polled = _run_slot(monkeypatch, s, tape, tickers)
        if "O:COLD" not in polled:
            skipped_at_least_once = True
    assert skipped_at_least_once, "precondition: O:COLD should have backed off"

    # The closing run ignores the ladder entirely.
    res, polled = _run_slot(monkeypatch, s, tape, tickers, now=_midsession(16, 30))
    assert sorted(polled) == ["O:COLD", "O:HOT"]
    assert res["skipped"] == 0


def test_closing_run_threshold() -> None:
    assert job._is_closing_run(_midsession(16, 30)) is True
    assert job._is_closing_run(_midsession(16, 25)) is True
    assert job._is_closing_run(_midsession(16, 24)) is False
    assert job._is_closing_run(_midsession(9, 30)) is False


def test_limited_run_does_not_wipe_state_for_unpolled_tickers(
    monkeypatch, tmp_path
) -> None:
    """--limit is a smoke-test switch; it must not cost the next real run."""
    import argparse
    from datetime import date

    from ingest.common.logging_utils import JsonlLogger

    s = _settings(tmp_path)
    all_tickers = ["O:A", "O:B", "O:C"]
    _run_slot(monkeypatch, s, {}, all_tickers)
    before = job._load_poll_state(s, date(2026, 9, 4))[1]
    assert set(before) == {"O:A", "O:B", "O:C"}

    monkeypatch.setattr(job, "_now_et", _midsession)
    monkeypatch.setattr(
        job, "compute_watchlist", lambda *a, **k: [{"ticker": t} for t in all_tickers]
    )
    monkeypatch.setattr(job, "MassiveClient", lambda *a, **k: _FakeClient({}))
    job._main_fn(
        argparse.Namespace(date="2026-09-04", limit=1, dry_run=False,
                           force=True, underlying=None),
        s, JsonlLogger(path=None, echo=False),
    )
    after = job._load_poll_state(s, date(2026, 9, 4))[1]
    assert set(after) == {"O:A", "O:B", "O:C"}, "a --limit run pruned live state"


def test_malformed_but_valid_json_state_polls_everything(tmp_path: Path) -> None:
    """Valid JSON in the wrong shape must not crash the job."""
    from datetime import date

    s = _settings(tmp_path)
    path = landing.meta_path(job.POLL_STATE_NAME, data_root=tmp_path)
    for payload in ('[1, 2, 3]', '"a string"',
                    '{"date": "2026-09-04", "run": 1, "tickers": {"O:A": [1]}}',
                    '{"date": "2026-09-04", "run": 1, "tickers": {"O:A": "nope"}}',
                    '{"date": "2026-09-04", "run": "x", "tickers": {}}'):
        path.write_text(payload, encoding="utf-8")
        assert job._load_poll_state(s, date(2026, 9, 4)) == (0, {}), payload

# Run-level failure semantics (drives _main_fn with a stubbed watchlist/client)
# ---------------------------------------------------------------------------

def _args(**over) -> argparse.Namespace:
    return argparse.Namespace(
        date=None, limit=None, dry_run=False, underlying=None, **over
    )


def test_run_fails_when_every_ticker_errors(tmp_path: Path, monkeypatch) -> None:
    """A 100% error rate is an outage (lost entitlement, broken endpoint) and
    must fail the run -- rows=0 with a green check is how it would hide."""
    monkeypatch.setattr(job, "compute_watchlist",
                        lambda *a, **k: [{"ticker": "O:SPY1"}, {"ticker": "O:SPY2"}])

    class _BrokenClient:
        def __init__(self, *a, **k) -> None:
            pass

        def paginate(self, path, params=None, limit=1000):
            raise RuntimeError("upstream exploded")

    monkeypatch.setattr(job, "MassiveClient", _BrokenClient)
    logger = JsonlLogger(path=None, echo=False)
    with pytest.raises(RuntimeError, match="every ticker poll failed"):
        job._main_fn(_args(), _settings(tmp_path), logger)


def test_run_fails_when_every_due_ticker_errors(tmp_path: Path, monkeypatch) -> None:
    """The outage test is about the tickers this slot polled, not the list.

    With backoff, a slot often polls only some of the watchlist. If every one
    of those polls fails, nothing was learned and the run must fail -- the
    old check compared with the whole list, so it stayed green whenever any
    ticker was backed off.
    """
    monkeypatch.setattr(job, "compute_watchlist",
                        lambda *a, **k: [{"ticker": "O:SPY1"}, {"ticker": "O:SPY2"}])
    monkeypatch.setattr(job, "_due_tickers", lambda tickers, *a, **k: ["O:SPY1"])

    class _BrokenClient:
        def __init__(self, *a, **k) -> None:
            pass

        def paginate(self, path, params=None, limit=1000):
            raise RuntimeError("upstream exploded")

    monkeypatch.setattr(job, "MassiveClient", _BrokenClient)
    logger = JsonlLogger(path=None, echo=False)
    with pytest.raises(RuntimeError, match=r"every ticker poll failed \(1/1\)"):
        job._main_fn(_args(), _settings(tmp_path), logger)


def test_a_slot_with_nothing_due_is_not_an_outage(tmp_path: Path, monkeypatch) -> None:
    """Zero polls and zero errors is a quiet slot, not a failed one."""
    monkeypatch.setattr(job, "compute_watchlist",
                        lambda *a, **k: [{"ticker": "O:SPY1"}])
    monkeypatch.setattr(job, "_due_tickers", lambda tickers, *a, **k: [])
    monkeypatch.setattr(job, "MassiveClient", lambda *a, **k: _FakeClient({}))
    summary = job._main_fn(_args(), _settings(tmp_path), JsonlLogger(path=None, echo=False))
    assert summary["polled"] == 0
    assert summary["errors"] == 0


def test_partial_failure_still_lands_good_tickers(tmp_path: Path, monkeypatch) -> None:
    """One bad ticker must not fail the run or drop the good ticker's cursor."""
    monkeypatch.setattr(job, "compute_watchlist",
                        lambda *a, **k: [{"ticker": "O:SPY1"}, {"ticker": "BOOM"}])

    class _FlakyClient:
        def __init__(self, *a, **k) -> None:
            pass

        def paginate(self, path, params=None, limit=1000):
            if path.endswith("BOOM"):
                raise RuntimeError("upstream exploded")
            return iter([_trade(42)])

    monkeypatch.setattr(job, "MassiveClient", _FlakyClient)
    settings = _settings(tmp_path)
    logger = JsonlLogger(path=None, echo=False)
    summary = job._main_fn(_args(), settings, logger)
    assert summary["rows"] == 1
    assert summary["errors"] == 1
    assert job._load_cursors(settings) == {"O:SPY1": 42}


# ---------------------------------------------------------------------------
# Partition by trade date, not fetch date
#
# An uncursored first poll returns a contract's entire history, so a single
# run routinely carries trades from months of sessions. Filing those under the
# run date is what put 1,594,219 foreign-day rows (87.6%) into dt=2026-09-01.
# ---------------------------------------------------------------------------

def _ns(y: int, m: int, d: int, hh: int, mm: int) -> int:
    """Epoch nanoseconds for an ET wall-clock instant."""
    from datetime import datetime

    from ingest.common import market_gate

    return int(
        datetime(y, m, d, hh, mm, tzinfo=market_gate.ET).timestamp()
    ) * 1_000_000_000


def test_trade_date_uses_et_not_utc() -> None:
    from datetime import date as _date

    # 20:00 ET on 2026-09-02 is 00:00 UTC on 2026-09-03: the UTC date is a
    # different day, and using it would misfile every evening print.
    assert job.trade_date(_ns(2026, 9, 2, 20, 0), _date(2026, 1, 1)) == _date(2026, 9, 2)
    assert job.trade_date(_ns(2026, 9, 2, 9, 30), _date(2026, 1, 1)) == _date(2026, 9, 2)


def test_trade_date_falls_back_when_unstamped() -> None:
    from datetime import date as _date

    assert job.trade_date(None, _date(2026, 9, 4)) == _date(2026, 9, 4)


def test_trade_date_does_not_lose_nanoseconds_to_float() -> None:
    """ns / 1e9 cannot represent these exactly; // 1_000_000_000 can."""
    from datetime import date as _date

    just_before_midnight = _ns(2026, 9, 3, 0, 0) - 1
    assert job.trade_date(just_before_midnight, _date(2000, 1, 1)) == _date(2026, 9, 2)


def test_by_trade_date_splits_a_run_across_sessions() -> None:
    from datetime import date as _date

    recs = [
        {"sip_timestamp_ns": _ns(2026, 9, 2, 10, 0)},
        {"sip_timestamp_ns": _ns(2026, 9, 3, 10, 0)},
        {"sip_timestamp_ns": _ns(2026, 9, 3, 11, 0)},
        {"sip_timestamp_ns": None},
    ]
    raw = [{"i": i} for i in range(4)]
    out = job._by_trade_date(recs, raw, _date(2026, 9, 3))
    assert sorted(out) == [_date(2026, 9, 2), _date(2026, 9, 3)]
    assert len(out[_date(2026, 9, 2)][1]) == 1
    # Two stamped + the unstamped one, which falls back to the run date.
    assert len(out[_date(2026, 9, 3)][1]) == 3
    # raw stays aligned with clean.
    assert out[_date(2026, 9, 2)][0] == [{"i": 0}]


def test_by_trade_date_requires_raw_and_clean_to_stay_aligned() -> None:
    from datetime import date as _date

    with pytest.raises(ValueError):
        job._by_trade_date([{"sip_timestamp_ns": None}], [], _date(2026, 9, 3))


def test_run_writes_each_trade_date_to_its_own_partition(monkeypatch, tmp_path) -> None:
    """The end-to-end property: dt= is the day the trade happened."""
    import argparse
    from datetime import date as _date

    from ingest.common.logging_utils import JsonlLogger

    old = _trade(_ns(2026, 5, 14, 10, 0))
    new = _trade(_ns(2026, 9, 4, 10, 0))
    s = _settings(tmp_path)
    monkeypatch.setattr(job, "_now_et", _midsession)
    monkeypatch.setattr(job, "compute_watchlist", lambda *a, **k: [{"ticker": "O:X"}])
    monkeypatch.setattr(
        job, "MassiveClient", lambda *a, **k: _FakeClient({"O:X": [old, new]})
    )
    job._main_fn(
        argparse.Namespace(date="2026-09-04", limit=None, dry_run=False,
                           force=True, underlying=None),
        s, JsonlLogger(path=None, echo=False),
    )
    parts = sorted(p.name for p in (tmp_path / "clean" / "option_trades").iterdir())
    assert parts == ["dt=2026-05-14", "dt=2026-09-04"], parts

    import pyarrow.parquet as pq
    for day in (_date(2026, 5, 14), _date(2026, 9, 4)):
        files = list((tmp_path / "clean" / "option_trades" / f"dt={day}").glob("*.parquet"))
        assert len(files) == 1
        t = pq.read_table(files[0], columns=["sip_timestamp_ns"])
        got = {job.trade_date(v, day) for v in t.column("sip_timestamp_ns").to_pylist()}
        assert got == {day}, f"dt={day} holds {got}"


def _write_flatfile_marker(root: Path, day: str, manifest: bool = True) -> None:
    """Land what a finished flatfile_pull leaves behind: parquet + manifest entry."""
    part = root / "clean" / "option_trades" / f"dt={day}"
    part.mkdir(parents=True, exist_ok=True)
    (part / "flatfile_pull-1000.parquet").write_bytes(b"")
    if manifest:
        path = landing.meta_path("flatfile_manifest.json", data_root=root)
        try:
            entries = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            entries = []
        entries.append({"dataset": job.FLATFILE_DATASET, "date": day, "md5": "x"})
        path.write_text(json.dumps(entries), encoding="utf-8")


def test_rows_for_days_the_flat_file_already_covers_are_dropped(
    monkeypatch, tmp_path
) -> None:
    """Backfilling a session the authoritative record already holds is noise."""
    import argparse

    from ingest.common.logging_utils import JsonlLogger

    _write_flatfile_marker(tmp_path, "2026-05-14")
    s = _settings(tmp_path)
    monkeypatch.setattr(job, "_now_et", _midsession)
    monkeypatch.setattr(job, "compute_watchlist", lambda *a, **k: [{"ticker": "O:X"}])
    monkeypatch.setattr(
        job,
        "MassiveClient",
        lambda *a, **k: _FakeClient(
            {"O:X": [_trade(_ns(2026, 5, 14, 10, 0)), _trade(_ns(2026, 9, 4, 10, 0))]}
        ),
    )
    job._main_fn(
        argparse.Namespace(date="2026-09-04", limit=None, dry_run=False,
                           force=True, underlying=None),
        s, JsonlLogger(path=None, echo=False),
    )
    covered = tmp_path / "clean" / "option_trades" / "dt=2026-05-14"
    assert list(covered.glob("trades_watchlist-*.parquet")) == [], (
        "wrote a REST file into a session the flat file already covers"
    )
    today = tmp_path / "clean" / "option_trades" / "dt=2026-09-04"
    assert len(list(today.glob("trades_watchlist-*.parquet"))) == 1


def test_uncovered_past_days_are_still_written(monkeypatch, tmp_path) -> None:
    """Only *covered* days are dropped; a gap the flat file lacks is kept."""
    import argparse

    from ingest.common.logging_utils import JsonlLogger

    s = _settings(tmp_path)
    monkeypatch.setattr(job, "_now_et", _midsession)
    monkeypatch.setattr(job, "compute_watchlist", lambda *a, **k: [{"ticker": "O:X"}])
    monkeypatch.setattr(
        job,
        "MassiveClient",
        lambda *a, **k: _FakeClient({"O:X": [_trade(_ns(2026, 9, 3, 10, 0))]}),
    )
    job._main_fn(
        argparse.Namespace(date="2026-09-04", limit=None, dry_run=False,
                           force=True, underlying=None),
        s, JsonlLogger(path=None, echo=False),
    )
    part = tmp_path / "clean" / "option_trades" / "dt=2026-09-03"
    assert len(list(part.glob("trades_watchlist-*.parquet"))) == 1


def test_today_is_never_dropped_even_if_a_flat_file_exists(
    monkeypatch, tmp_path
) -> None:
    """The same-day capture is the point of the job; it outranks the check."""
    import argparse

    from ingest.common.logging_utils import JsonlLogger

    _write_flatfile_marker(tmp_path, "2026-09-04")
    s = _settings(tmp_path)
    monkeypatch.setattr(job, "_now_et", _midsession)
    monkeypatch.setattr(job, "compute_watchlist", lambda *a, **k: [{"ticker": "O:X"}])
    monkeypatch.setattr(
        job,
        "MassiveClient",
        lambda *a, **k: _FakeClient({"O:X": [_trade(_ns(2026, 9, 4, 10, 0))]}),
    )
    job._main_fn(
        argparse.Namespace(date="2026-09-04", limit=None, dry_run=False,
                           force=True, underlying=None),
        s, JsonlLogger(path=None, echo=False),
    )
    part = tmp_path / "clean" / "option_trades" / "dt=2026-09-04"
    assert len(list(part.glob("trades_watchlist-*.parquet"))) == 1


def test_a_parquet_without_a_manifest_entry_is_not_coverage(
    monkeypatch, tmp_path
) -> None:
    """The race Copilot found: write_clean has no temp-then-rename.

    flatfile_pull runs at 11:05 and this job runs straight through it, so a
    half-written parquet can be sitting at its final path with no manifest
    entry yet. Treating that as coverage would drop the REST rows and then
    persist cursors past them, leaving no copy of those trades anywhere.
    """
    import argparse

    from ingest.common.logging_utils import JsonlLogger

    _write_flatfile_marker(tmp_path, "2026-05-14", manifest=False)
    s = _settings(tmp_path)
    monkeypatch.setattr(job, "_now_et", _midsession)
    monkeypatch.setattr(job, "compute_watchlist", lambda *a, **k: [{"ticker": "O:X"}])
    monkeypatch.setattr(
        job,
        "MassiveClient",
        lambda *a, **k: _FakeClient({"O:X": [_trade(_ns(2026, 5, 14, 10, 0))]}),
    )
    job._main_fn(
        argparse.Namespace(date="2026-09-04", limit=None, dry_run=False,
                           force=True, underlying=None),
        s, JsonlLogger(path=None, echo=False),
    )
    part = tmp_path / "clean" / "option_trades" / "dt=2026-05-14"
    assert len(list(part.glob("trades_watchlist-*.parquet"))) == 1, (
        "dropped REST rows on the strength of an unfinished flat-file write"
    )


def test_manifest_entry_without_a_parquet_is_not_coverage(tmp_path) -> None:
    """The other direction: an entry whose parquet has since been pruned."""
    from datetime import date as _date

    s = _settings(tmp_path)
    path = landing.meta_path("flatfile_manifest.json", data_root=tmp_path)
    path.write_text(
        json.dumps([{"dataset": job.FLATFILE_DATASET, "date": "2026-05-14"}]),
        encoding="utf-8",
    )
    completed = job._completed_flatfile_dates(s)
    assert "2026-05-14" in completed
    assert job._flatfile_covered(s, _date(2026, 5, 14), completed) is False


def test_unreadable_manifest_means_nothing_is_covered(tmp_path) -> None:
    """Fail toward keeping data, never toward dropping it."""
    from datetime import date as _date

    s = _settings(tmp_path)
    _write_flatfile_marker(tmp_path, "2026-05-14")
    landing.meta_path("flatfile_manifest.json", data_root=tmp_path).write_text(
        "{not json", encoding="utf-8"
    )
    completed = job._completed_flatfile_dates(s)
    assert completed == set()
    assert job._flatfile_covered(s, _date(2026, 5, 14), completed) is False
