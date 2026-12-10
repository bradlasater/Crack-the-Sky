"""Tests for ws_minute_bars: universe selection, subscribe batching, harness.

The capture harness test runs a fabricated websocket server (``websockets``)
that auths, ACKs chunked subscriptions, emits AM events and drops the first
connection — proving the supervisor reconnects and re-subscribes fully
(multi-message) and that events reach the JSONL writer. Fully offline.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import time
from datetime import date, timedelta
from pathlib import Path

import pytest

from ingest import schemas
from ingest.common import landing, market_gate
from ingest.common.config import Settings
from ingest.common.logging_utils import JsonlLogger
from ingest.jobs import ws_minute_bars as wsjob


def _settings(data_root: Path, ws_url: str = "ws://127.0.0.1:9") -> Settings:
    return Settings(
        massive_api_key="test-key",
        data_root=data_root,
        log_root=data_root / "logs",
        ws_delayed_url=ws_url,
    )


def _write_contracts_partition(settings: Settings, tickers: list[str], run_date) -> None:
    """Land a clean ``contracts`` partition with one record per ticker."""
    records = [
        schemas.contract_record(
            {
                "ticker": t,
                "underlying_ticker": "SPY" if t.startswith("O:SPY") else "SPX",
                "contract_type": "call",
                "exercise_style": "american",
                "expiration_date": run_date.isoformat(),
                "strike_price": 700.0 + i,
                "shares_per_contract": 100,
            }
        )
        for i, t in enumerate(tickers)
    ]
    landing.write_clean("contracts", run_date, records, job="test",
                        data_root=settings.data_root)


# ---------------------------------------------------------------------------
# Universe selection / batching
# ---------------------------------------------------------------------------

def test_subscribe_chunks_are_explicit_and_bounded():
    tickers = [f"O:SPY{i:05d}" for i in range(7)]
    chunks = wsjob.subscribe_chunks(tickers, chunk_size=3)
    assert [c.count("AM.") for c in chunks] == [3, 3, 1]
    assert chunks[0] == "AM.O:SPY00000,AM.O:SPY00001,AM.O:SPY00002"
    # every ticker subscribed exactly once, all explicit (no wildcards)
    joined = ",".join(chunks)
    assert "*" not in joined
    assert sorted(joined.replace("AM.", "").split(",")) == sorted(tickers)


def test_contract_universe_requires_partition(tmp_path):
    settings = _settings(tmp_path)
    with pytest.raises(RuntimeError, match="run contracts_sync first"):
        wsjob.contract_universe(settings, market_gate.today_et(), ["SPY"])


def test_contract_universe_prefix_filter(tmp_path):
    settings = _settings(tmp_path)
    today = market_gate.today_et()
    _write_contracts_partition(
        settings,
        ["O:SPY260918C00700000", "O:SPX260918C07000000", "O:SPXW260918C07000000",
         "O:AAPL260918C00100000"],
        today,
    )
    tickers = wsjob.select_tickers(settings, today, ["SPY", "SPX"], None)
    # SPXW flows through the O:SPX prefix; other underlyings are excluded
    assert tickers == [
        "O:SPX260918C07000000", "O:SPXW260918C07000000", "O:SPY260918C00700000",
    ]
    spy_only = wsjob.select_tickers(settings, today, ["SPY"], None)
    assert spy_only == ["O:SPY260918C00700000"]


def test_contract_universe_rejects_lookalike_roots(tmp_path):
    """O:SPXL/O:SPXU are Direxion 3x ETFs, not SPX options: a bare
    ``startswith("O:SPX")`` admits them; the anchored root regex must not."""
    settings = _settings(tmp_path)
    today = market_gate.today_et()
    _write_contracts_partition(
        settings,
        ["O:SPX260918C07000000", "O:SPXW260918C07000000",
         "O:SPXL260918C00050000", "O:SPXU260918P00020000"],
        today,
    )
    tickers = wsjob.select_tickers(settings, today, ["SPX"], None)
    assert tickers == ["O:SPX260918C07000000", "O:SPXW260918C07000000"]


def test_universe_re_escapes_user_supplied_roots():
    """--underlying is user input: a metacharacter in a root must be matched
    literally, never as regex. ``SP.X`` unescaped would also match SPX."""
    pattern = wsjob._universe_re(["SP.X"])
    assert pattern.match("O:SP.X260918C00700000")
    assert not pattern.match("O:SPX260918C00700000")


def test_select_tickers_limit_prefers_hot(tmp_path):
    settings = _settings(tmp_path)
    today = market_gate.today_et()
    tickers = [f"O:SPY260918C00{i}00000" for i in range(10)]
    _write_contracts_partition(settings, tickers, today)
    # land a SPY reference price so "hot" selection can centre on it
    bars = [{
        "ticker": "SPY", "start_ms": 1, "open": None, "high": None, "low": None,
        "close": 704.5, "volume": None, "vwap": None, "transactions": None,
    }]
    landing.write_clean("underlying_minute_bars", today, bars, job="test",
                        data_root=settings.data_root)
    picked = wsjob.select_tickers(settings, today, ["SPY"], 2)
    # strikes are 700..709; closest to 704.5 win
    assert picked == ["O:SPY260918C00400000", "O:SPY260918C00500000"]


def test_parse_events_and_ack_detection():
    frame = json.dumps([
        {"ev": "status", "status": "success", "message": "subscribed to: AM.O:SPY1"},
        {"ev": "AM", "sym": "O:SPY1", "v": 10, "av": 10, "op": 1.0, "vw": 1.0,
         "o": 1.0, "c": 1.1, "h": 1.2, "l": 0.9, "a": 1.05, "z": 3,
         "s": 111, "e": 222},
    ])
    assert wsjob.is_subscribe_ack(frame)
    recs = wsjob.parse_events(frame)
    assert len(recs) == 1 and recs[0]["sym"] == "O:SPY1"
    assert recs[0]["s"] == 111 and recs[0]["e"] == 222 and "recv_ms" in recs[0]
    assert not wsjob.is_subscribe_ack(json.dumps([{"ev": "AM", "sym": "X"}]))


# ---------------------------------------------------------------------------
# Fabricated-server harness: reconnect + full multi-message re-subscribe
# ---------------------------------------------------------------------------

def test_capture_reconnects_and_resubscribes(tmp_path, monkeypatch):
    from websockets.asyncio.server import serve

    monkeypatch.setattr(wsjob, "HEARTBEAT_TIMEOUT_S", 0.5)
    monkeypatch.setattr(wsjob, "BACKOFF_MIN_S", 0.1)
    monkeypatch.setattr(wsjob, "BACKOFF_MAX_S", 0.5)

    tickers = [f"O:SPY260918C00{i}00000" for i in range(5)]
    chunks = wsjob.subscribe_chunks(tickers, chunk_size=2)  # 3 messages
    assert len(chunks) == 3

    connections: list[dict] = []

    async def handler(ws):
        state = {"subscribes": [], "authed": False}
        connections.append(state)
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("action") == "auth":
                    state["authed"] = True
                    await ws.send(json.dumps(
                        [{"ev": "status", "status": "auth_success"}]))
                elif msg.get("action") == "subscribe":
                    state["subscribes"].append(msg["params"])
                    await ws.send(json.dumps([{
                        "ev": "status", "status": "success",
                        "message": f"subscribed to: {msg['params']}",
                    }]))
                    await ws.send(json.dumps([{
                        "ev": "AM", "sym": tickers[0], "v": 5, "av": 5,
                        "op": 1.0, "vw": 1.0, "o": 1.0, "c": 1.0, "h": 1.0,
                        "l": 1.0, "a": 1.0, "z": 1, "s": 1, "e": 2,
                    }]))
                if len(state["subscribes"]) == len(chunks) and len(connections) == 1:
                    await ws.close()  # drop the first connection -> reconnect
        finally:
            pass

    async def run() -> dict:
        server = await serve(handler, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            settings = _settings(tmp_path, ws_url=f"ws://127.0.0.1:{port}")
            logger = JsonlLogger(echo=False)
            writer = wsjob.HourlyJsonlWriter(tmp_path, market_gate.today_et(), logger)
            writer.start()
            try:
                deadline = market_gate.now_et() + timedelta(seconds=4)
                return await wsjob._capture(settings, logger, market_gate.today_et(),
                                            deadline, writer, chunks)
            finally:
                writer.stop()
                writer.join(timeout=10)
                logger.close()
        finally:
            server.close()

    stats = asyncio.run(asyncio.wait_for(run(), timeout=30))

    # reconnect happened and every connection got the full multi-message
    # subscription (auth -> 3 chunked subscribe messages, in order)
    assert stats["reconnects"] >= 1
    assert len(connections) >= 2
    for state in connections:
        assert state["authed"]
        assert state["subscribes"] == chunks
    # AM events from both connections reached the writer
    assert stats["events"] >= 2
    assert stats["distinct_symbols"] >= 1


def test_auth_failed_is_fatal_no_reconnect(tmp_path, monkeypatch):
    """auth_failed means the key is wrong; retrying would just hammer the API."""
    from websockets.asyncio.server import serve

    monkeypatch.setattr(wsjob, "BACKOFF_MIN_S", 0.05)

    connections = 0

    async def handler(ws):
        nonlocal connections
        connections += 1
        async for raw in ws:
            if json.loads(raw).get("action") == "auth":
                await ws.send(json.dumps(
                    [{"ev": "status", "status": "auth_failed", "message": "bad key"}]))

    async def run():
        server = await serve(handler, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            settings = _settings(tmp_path, ws_url=f"ws://127.0.0.1:{port}")
            logger = JsonlLogger(echo=False)
            writer = wsjob.HourlyJsonlWriter(tmp_path, market_gate.today_et(), logger)
            writer.start()
            try:
                deadline = market_gate.now_et() + timedelta(seconds=5)
                await wsjob._capture(settings, logger, market_gate.today_et(),
                                     deadline, writer, ["AM.O:SPY1"])
            finally:
                writer.stop()
                writer.join(timeout=10)
                logger.close()
        finally:
            server.close()

    with pytest.raises(wsjob._FatalAuth):
        asyncio.run(asyncio.wait_for(run(), timeout=15))
    assert connections == 1


def test_auth_timeout_recycles_instead_of_exiting(tmp_path, monkeypatch):
    """A server that talks but never confirms auth is transient, not fatal:
    the supervisor must recycle the connection rather than exit 1."""
    from websockets.asyncio.server import serve

    monkeypatch.setattr(wsjob, "AUTH_TIMEOUT_S", 0.4)
    monkeypatch.setattr(wsjob, "BACKOFF_MIN_S", 0.05)
    monkeypatch.setattr(wsjob, "BACKOFF_MAX_S", 0.2)

    connections = 0

    async def handler(ws):
        nonlocal connections
        connections += 1
        async for raw in ws:
            if json.loads(raw).get("action") == "auth":
                # Chatty, but never auth_success: the auth wait must exhaust
                # its deadline and raise, not fall through as "auth_failed".
                for _ in range(20):
                    await ws.send(json.dumps(
                        [{"ev": "status", "status": "connected"}]))
                    await asyncio.sleep(0.02)

    async def run() -> dict:
        server = await serve(handler, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            settings = _settings(tmp_path, ws_url=f"ws://127.0.0.1:{port}")
            logger = JsonlLogger(echo=False)
            writer = wsjob.HourlyJsonlWriter(tmp_path, market_gate.today_et(), logger)
            writer.start()
            try:
                deadline = market_gate.now_et() + timedelta(seconds=3)
                return await wsjob._capture(settings, logger, market_gate.today_et(),
                                            deadline, writer, ["AM.O:SPY1"])
            finally:
                writer.stop()
                writer.join(timeout=10)
                logger.close()
        finally:
            server.close()

    stats = asyncio.run(asyncio.wait_for(run(), timeout=20))
    assert stats["connects"] >= 2, "auth timeout must recycle the connection"
    assert stats["reconnects"] >= 1


# ---------------------------------------------------------------------------
# Reading the capture back
# ---------------------------------------------------------------------------
#
# parse_events reads a *frame off the wire*; the writer persists records that
# have already been projected onto AM_FIELDS, so the ev discriminator is gone
# by the time they hit disk. Feeding a persisted line to parse_events silently
# yields nothing, which is exactly what reconcile did -- reporting ws_rows=0
# on days the capture worked perfectly.

def test_parse_persisted_line_reads_a_writer_projected_record():
    line = json.dumps({
        "sym": "O:SPY260930C00780000", "v": 10, "av": 2416, "op": 3.18,
        "vw": 3.47, "o": 3.47, "c": 3.47, "h": 3.47, "l": 3.47, "a": 3.23,
        "z": 2, "s": 1788277440000, "e": 1788277500000, "recv_ms": 1788278402085,
    })
    recs = wsjob.parse_persisted_line(line)
    assert len(recs) == 1
    assert recs[0]["sym"] == "O:SPY260930C00780000"
    assert recs[0]["v"] == 10


def test_parse_events_would_have_dropped_that_line():
    """The bug, pinned: the projection has no ``ev`` for parse_events to match."""
    line = json.dumps({"sym": "O:SPY260930C00780000", "v": 10})
    assert wsjob.parse_events(line) == []
    assert len(wsjob.parse_persisted_line(line)) == 1


def test_parse_persisted_line_still_reads_a_legacy_raw_frame():
    """Archives written before the projection existed must keep reading."""
    frame = json.dumps([
        {"ev": "AM", "sym": "O:SPX260901P07425000", "v": 50, "s": 1, "e": 2},
        {"ev": "status", "status": "connected"},
    ])
    recs = wsjob.parse_persisted_line(frame)
    assert len(recs) == 1
    assert recs[0]["sym"] == "O:SPX260901P07425000"


@pytest.mark.parametrize("line", [
    "", "   ", "not json", "[", "null", "123", '"a string"',
    json.dumps([1, 2, 3]),
    json.dumps({"v": 10}),            # no sym: not attributable to a contract
    json.dumps({"sym": "", "v": 10}),  # empty sym, likewise
])
def test_parse_persisted_line_rejects_malformed_input(line):
    assert wsjob.parse_persisted_line(line) == []


def test_writer_output_round_trips_through_the_reader(tmp_path):
    """The two halves must agree: whatever the writer writes, the reader reads."""
    logger = JsonlLogger(path=None, echo=False)
    writer = wsjob.HourlyJsonlWriter(tmp_path, date(2026, 9, 1), logger)
    writer.start()
    records = wsjob.parse_events(json.dumps([
        {"ev": "AM", "sym": "O:SPY1", "v": 3, "s": 1, "e": 2},
        {"ev": "AM", "sym": "O:SPY2", "v": 7, "s": 1, "e": 2},
    ]))
    for rec in records:
        writer.queue.put(rec)
    writer.stop()
    writer.join(timeout=10)

    part = tmp_path / "raw" / wsjob.DATASET / "dt=2026-09-01"
    lines = [
        line
        for f in sorted(part.glob("*.jsonl*"))
        for line in _read_lines(f)
    ]
    read_back = [r for line in lines for r in wsjob.parse_persisted_line(line)]
    assert [r["sym"] for r in read_back] == ["O:SPY1", "O:SPY2"]
    assert sum(r["v"] for r in read_back) == 10


def _read_lines(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as fh:
        return [line for line in fh if line.strip()]


def test_writer_survives_a_write_error(tmp_path, monkeypatch):
    """A failed open/write must not kill the writer thread: it would silently
    drop every later record, and stop() would hang forever on queue.join()."""
    logger = JsonlLogger(path=None, echo=False)
    writer = wsjob.HourlyJsonlWriter(tmp_path, date(2026, 9, 1), logger)
    orig_open = wsjob.HourlyJsonlWriter._open
    attempts = {"n": 0}

    def flaky_open(self, hour):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OSError("disk full")
        orig_open(self, hour)

    monkeypatch.setattr(wsjob.HourlyJsonlWriter, "_open", flaky_open)
    writer.start()
    writer.queue.put({"sym": "O:SPY1", "v": 1, "s": 1, "e": 2})  # hits the failure
    writer.queue.put({"sym": "O:SPY2", "v": 2, "s": 1, "e": 2})  # lands after recovery
    writer.stop()
    writer.join(timeout=10)
    assert not writer.is_alive(), "writer must keep draining after an error"
    assert writer.rows_written == 1
    assert writer.errors == 1


def test_writer_errors_fail_the_run(tmp_path, monkeypatch):
    """A run that loses records to writer errors must report failure even
    when later records land: rows_written > 0 alone used to make the terminal
    ping green, hiding a partially lost capture. And the exit code agrees
    with the /fail ping -- Healthchecks is the alert channel."""
    settings = _settings(tmp_path)
    monkeypatch.setattr(wsjob.Settings, "load", lambda: settings)
    monkeypatch.setattr(wsjob, "select_tickers",
                        lambda *a, **k: ["O:SPY1", "O:SPY2"])
    pings: list[tuple] = []
    monkeypatch.setattr(
        wsjob, "ping",
        lambda url, suffix="", autocreate=False, body=None:
            pings.append((url, suffix, body)),
    )

    async def fake_capture(settings, logger, run_date, deadline, writer, chunks,
                           liveness_url=None, liveness_autocreate=False):
        writer.queue.put({"sym": "O:SPY1", "v": 1, "s": 1, "e": 2})  # hits the failure
        writer.queue.put({"sym": "O:SPY2", "v": 2, "s": 1, "e": 2})  # lands after recovery
        return {"connects": 1, "reconnects": 0, "frames": 2, "events": 2,
                "distinct_symbols": 2}

    monkeypatch.setattr(wsjob, "_capture", fake_capture)

    orig_open = wsjob.HourlyJsonlWriter._open
    attempts = {"n": 0}

    def flaky_open(self, hour):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OSError("disk full")
        orig_open(self, hour)

    monkeypatch.setattr(wsjob.HourlyJsonlWriter, "_open", flaky_open)

    rc = wsjob.main(["--date", "2026-09-02", "--force", "--duration-minutes", "1"])

    assert rc == 1, "a failed capture must exit nonzero, like the /fail ping"
    assert ("/start",) in [(s,) for _, s, _ in pings]
    fails = [body for _, suffix, body in pings if suffix == "/fail"]
    assert fails, "writer errors must fail the run's terminal ping"
    assert "writer" in fails[-1]
    assert not any(suffix == "" for _, suffix, _ in pings), "no green terminal ping"


def test_zero_row_capture_exits_nonzero(tmp_path, monkeypatch):
    """A full capture window with an ACKed subscription and zero rows is a
    failed run: /fail was already pinged, but the exit code used to stay 0,
    so cron and Healthchecks disagreed about the same run."""
    settings = _settings(tmp_path)
    monkeypatch.setattr(wsjob.Settings, "load", lambda: settings)
    monkeypatch.setattr(wsjob, "select_tickers", lambda *a, **k: ["O:SPY1"])
    pings: list[tuple] = []
    monkeypatch.setattr(
        wsjob, "ping",
        lambda url, suffix="", autocreate=False, body=None:
            pings.append((url, suffix, body)),
    )

    async def quiet_capture(settings, logger, run_date, deadline, writer, chunks,
                            liveness_url=None, liveness_autocreate=False):
        return {"connects": 1, "reconnects": 0, "frames": 1, "events": 0,
                "distinct_symbols": 0}

    monkeypatch.setattr(wsjob, "_capture", quiet_capture)

    rc = wsjob.main(["--date", "2026-09-02", "--force", "--duration-minutes", "1"])

    assert rc == 1
    fails = [body for _, suffix, body in pings if suffix == "/fail"]
    assert fails and "0 rows" in fails[-1]
    assert not any(suffix == "" for _, suffix, _ in pings), "no green terminal ping"


def test_holiday_skip_stays_green(tmp_path, monkeypatch):
    """A non-trading day is not a failed run: the market gate exits 0 and the
    terminal ping stays green -- only genuine capture failures go nonzero."""
    settings = _settings(tmp_path)
    monkeypatch.setattr(wsjob.Settings, "load", lambda: settings)
    pings: list[tuple] = []
    monkeypatch.setattr(
        wsjob, "ping",
        lambda url, suffix="", autocreate=False, body=None:
            pings.append((url, suffix, body)),
    )

    with pytest.raises(SystemExit) as excinfo:
        wsjob.main(["--date", "2026-09-05"])  # a Saturday

    assert excinfo.value.code == 0
    assert any(suffix == "" for _, suffix, _ in pings), "holiday skip pings green"
    assert not any(suffix == "/fail" for _, suffix, _ in pings)


# ---------------------------------------------------------------------------
# Auth deadline: the budget is total, not per frame
# ---------------------------------------------------------------------------

def test_auth_deadline_is_total_not_per_frame(tmp_path, monkeypatch):
    """Each recv gets the *remaining* auth budget, not a fresh full timeout:
    a server drip-feeding status frames near the deadline used to keep auth
    alive for almost 2x AUTH_TIMEOUT_S, delaying reconnects."""
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve
    from websockets.exceptions import ConnectionClosed

    monkeypatch.setattr(wsjob, "AUTH_TIMEOUT_S", 0.35)

    async def handler(ws):
        async for raw in ws:
            if json.loads(raw).get("action") == "auth":
                # Chatty but never auth_success: a frame lands well inside
                # every per-frame window, so only a shared deadline can fire.
                try:
                    while True:
                        await ws.send(json.dumps(
                            [{"ev": "status", "status": "connected"}]))
                        await asyncio.sleep(0.1)
                except ConnectionClosed:
                    return

    async def run() -> float:
        server = await serve(handler, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            settings = _settings(tmp_path, ws_url=f"ws://127.0.0.1:{port}")
            logger = JsonlLogger(echo=False)
            try:
                start = time.monotonic()
                async with connect(settings.ws_delayed_url) as ws:
                    with pytest.raises(TimeoutError):
                        await wsjob._auth_and_subscribe(ws, settings, logger, [])
                return time.monotonic() - start
            finally:
                logger.close()
        finally:
            server.close()

    elapsed = asyncio.run(asyncio.wait_for(run(), timeout=10))
    assert elapsed < wsjob.AUTH_TIMEOUT_S * 1.5


def test_writer_survives_a_failing_error_log(tmp_path, monkeypatch):
    """The recovery log writes+flushes too, so the same disk-full that
    triggered the handler can raise from logger.log itself. That must not
    kill the writer thread either: the record is already counted, and an
    undrained queue would hang stop() forever."""
    logger = JsonlLogger(path=None, echo=False)
    writer = wsjob.HourlyJsonlWriter(tmp_path, date(2026, 9, 1), logger)

    def always_fail(self, hour):
        raise OSError("disk full")

    monkeypatch.setattr(wsjob.HourlyJsonlWriter, "_open", always_fail)
    orig_log = logger.log

    def exploding_log(event, **kw):
        if event == "ws_writer_error":
            raise OSError("disk full")
        orig_log(event, **kw)

    monkeypatch.setattr(logger, "log", exploding_log)
    writer.start()
    writer.queue.put({"sym": "O:SPY1", "v": 1, "s": 1, "e": 2})
    writer.queue.put({"sym": "O:SPY2", "v": 2, "s": 1, "e": 2})
    writer.stop()
    writer.join(timeout=10)
    assert not writer.is_alive(), "a failing error log must not kill the writer"
    assert writer.errors == 2


def test_silent_server_logs_ws_auth_timeout(tmp_path, monkeypatch):
    """A server that sends nothing trips wait_for inside the auth loop. That
    timeout must go through the dedicated ws_auth_timeout log before raising;
    an uncaught wait_for bypassed it and _capture then misreported the auth
    failure as a 90s heartbeat loss."""
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve

    monkeypatch.setattr(wsjob, "AUTH_TIMEOUT_S", 0.3)

    async def handler(ws):
        async for _raw in ws:  # receive auth, answer with silence
            continue

    events: list[str] = []

    class StubLogger:
        def log(self, event, **kw):
            events.append(event)

    async def run() -> None:
        server = await serve(handler, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            settings = _settings(tmp_path, ws_url=f"ws://127.0.0.1:{port}")
            async with connect(settings.ws_delayed_url) as ws:
                with pytest.raises(TimeoutError):
                    await wsjob._auth_and_subscribe(ws, settings, StubLogger(), [])
        finally:
            server.close()

    asyncio.run(asyncio.wait_for(run(), timeout=10))
    assert "ws_auth_timeout" in events


# ---------------------------------------------------------------------------
# ws_minute_bars_alive on weekday holidays and early closes
#
# The liveness check is a cron check, "*/5 10-15 * * 1-5" with a 10-minute
# grace, on every weekday. Healthchecks marks it down at (the next expected
# tick after the last ping) + grace. So for every tick t from 10:00 to 15:55
# there must be a ping inside [t, t + grace], or the check pages.
# ---------------------------------------------------------------------------

HOLIDAY = date(2026, 11, 26)      # a Thursday
EARLY_CLOSE = date(2026, 11, 27)  # a Friday, 13:00 close
ALIVE_SLUG = "massive-ws-minute-bars-alive"
RUN_SLUG = "massive-ws-minute-bars"


def _calendar(data_root: Path) -> None:
    meta = data_root / "_meta"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "holidays.json").write_text(json.dumps([
        {"date": HOLIDAY.isoformat(), "status": "closed"},
        {"date": EARLY_CLOSE.isoformat(), "status": "early-close", "early_close": True},
    ]), encoding="utf-8")


def _clocked(monkeypatch, tmp_path, start):
    """Settings with monitoring on, a fake ET clock and a ping recorder.

    Sleeping advances the fake clock, so a day-long hold runs in
    milliseconds. Returns (settings, clock, pings), where each ping is
    (time, slug, suffix, body).
    """
    settings = Settings(massive_api_key="test-key", data_root=tmp_path,
                        log_root=tmp_path / "logs", healthchecks_ping_key="pk")
    _calendar(tmp_path)
    monkeypatch.setattr(wsjob.Settings, "load", lambda: settings)
    clock = {"now": start}
    monkeypatch.setattr(market_gate, "now_et", lambda: clock["now"])

    def fake_sleep(seconds: float) -> None:
        clock["now"] += timedelta(seconds=seconds)

    # raising=False: the hook is part of the fix, and these tests must fail
    # on the old code by what they observe, not by a missing attribute.
    monkeypatch.setattr(wsjob, "_sleep", fake_sleep, raising=False)
    pings: list[tuple] = []

    def record(url, suffix="", autocreate=False, body=None):
        if url:
            pings.append((clock["now"], url.rsplit("/", 1)[-1], suffix, body))

    monkeypatch.setattr(wsjob, "ping", record)
    return settings, clock, pings


def _et(day: date, hh: int, mm: int, ss: int = 0):
    from datetime import datetime

    return datetime(day.year, day.month, day.day, hh, mm, ss, tzinfo=market_gate.ET)


def _uncovered_ticks(pings, day: date) -> list[str]:
    """Liveness ticks on ``day`` that would breach their grace."""
    grace = timedelta(minutes=10)
    alive = [t for t, slug, suffix, _ in pings if slug == ALIVE_SLUG and suffix == ""]
    missed = []
    for hour in range(10, 16):
        for minute in range(0, 60, 5):
            tick = _et(day, hour, minute)
            if not any(tick <= t <= tick + grace for t in alive):
                missed.append(f"{hour:02d}:{minute:02d}")
    return missed


def test_the_hold_matches_the_schedule_json_check() -> None:
    """The hold's end is derived from the check's schedule; keep them in step."""
    schedule = json.loads(
        (Path(__file__).resolve().parents[1] / "deploy" / "schedule.json")
        .read_text(encoding="utf-8")
    )
    check = schedule["extra_checks"][wsjob.LIVENESS_JOB]
    assert check["owner"] == wsjob.JOB
    assert check["schedule"] == "*/5 10-15 * * 1-5"  # last tick 15:55
    assert wsjob.LIVENESS_LAST_TICK.strftime("%H:%M") == "15:55"
    assert timedelta(minutes=check["grace_min"]) > wsjob.LIVENESS_HOLD_MARGIN
    assert wsjob.LIVENESS_JOB in wsjob.owned_extra_checks(wsjob.JOB)


def test_weekday_holiday_keeps_the_liveness_check_green(tmp_path, monkeypatch):
    """The holiday gate used to exit at 09:25 and never ping the liveness
    check, which then paged at 10:10 on every weekday holiday."""
    _settings_, clock, pings = _clocked(monkeypatch, tmp_path, _et(HOLIDAY, 9, 25))

    with pytest.raises(SystemExit) as excinfo:
        wsjob.main([])

    assert excinfo.value.code == 0
    assert _uncovered_ticks(pings, HOLIDAY) == []
    last_alive = max(t for t, slug, _, _ in pings if slug == ALIVE_SLUG)
    assert last_alive > _et(HOLIDAY, 15, 55), "a ping after the last tick ends the day"
    assert clock["now"] < _et(HOLIDAY, 16, 5), "the hold ends just after 15:55"
    run = [(t, suffix) for t, slug, suffix, _ in pings if slug == RUN_SLUG]
    assert run[0] == (_et(HOLIDAY, 9, 25), "/start")
    assert run[-1][1] == "" and run[-1][0] >= last_alive, "settled green after the hold"
    assert not any(suffix == "/fail" for _, _, suffix, _ in pings)


def test_holiday_hold_is_skipped_for_a_date_that_is_not_today(tmp_path, monkeypatch):
    """A --date run for another day must exit at once, not sit until 15:57."""
    _settings_, clock, pings = _clocked(monkeypatch, tmp_path, _et(date(2026, 12, 1), 9, 25))
    with pytest.raises(SystemExit):
        wsjob.main(["--date", HOLIDAY.isoformat()])
    assert not any(slug == ALIVE_SLUG for _, slug, _, _ in pings)
    assert clock["now"] == _et(date(2026, 12, 1), 9, 25)


def _fake_capture(clock, rows: int):
    async def capture(settings, logger, run_date, deadline, writer, chunks,
                      liveness_url=None, liveness_autocreate=False):
        # The real read loop pings the liveness check on each 5-minute stats
        # tick and once more at the deadline.
        while clock["now"] + timedelta(minutes=5) < deadline:
            clock["now"] += timedelta(minutes=5)
            wsjob.ping(liveness_url, "", liveness_autocreate, body="stats")
        clock["now"] = deadline
        wsjob.ping(liveness_url, "", liveness_autocreate, body="stats")
        for i in range(rows):
            writer.queue.put({"sym": "O:SPY1", "v": i, "s": 1, "e": 2})
        return {"connects": 1, "reconnects": 0, "frames": rows, "events": rows,
                "distinct_symbols": min(rows, 1)}

    return capture


def test_early_close_keeps_the_liveness_check_green(tmp_path, monkeypatch):
    """On a 13:00 close the capture ends at 13:35, but the check expects
    pings until 15:55; without the hold it paged at 13:50."""
    _settings_, clock, pings = _clocked(monkeypatch, tmp_path, _et(EARLY_CLOSE, 9, 25))
    monkeypatch.setattr(wsjob, "select_tickers", lambda *a, **k: ["O:SPY1"])
    monkeypatch.setattr(wsjob, "_capture", _fake_capture(clock, rows=3))

    assert wsjob.main([]) == 0

    assert _uncovered_ticks(pings, EARLY_CLOSE) == []
    run = [(t, suffix) for t, slug, suffix, _ in pings if slug == RUN_SLUG]
    assert run[-1] == (_et(EARLY_CLOSE, 13, 35), ""), "the outcome is settled at 13:35"
    assert clock["now"] < _et(EARLY_CLOSE, 16, 5)


def test_a_failed_early_close_capture_fails_at_once_and_still_holds(tmp_path, monkeypatch):
    """The /fail must not wait for the hold; the exit code still says failed."""
    _settings_, clock, pings = _clocked(monkeypatch, tmp_path, _et(EARLY_CLOSE, 9, 25))
    monkeypatch.setattr(wsjob, "select_tickers", lambda *a, **k: ["O:SPY1"])
    monkeypatch.setattr(wsjob, "_capture", _fake_capture(clock, rows=0))

    assert wsjob.main([]) == 1

    fails = [t for t, slug, suffix, _ in pings if slug == RUN_SLUG and suffix == "/fail"]
    assert fails == [_et(EARLY_CLOSE, 13, 35)]
    assert _uncovered_ticks(pings, EARLY_CLOSE) == []


def test_a_regular_day_does_not_hold(tmp_path, monkeypatch):
    day = date(2026, 11, 25)
    _settings_, clock, pings = _clocked(monkeypatch, tmp_path, _et(day, 9, 25))
    monkeypatch.setattr(wsjob, "select_tickers", lambda *a, **k: ["O:SPY1"])
    monkeypatch.setattr(wsjob, "_capture", _fake_capture(clock, rows=3))

    assert wsjob.main([]) == 0
    assert clock["now"] == _et(day, 16, 35), "no hold after the 16:35 window end"
    assert pings[-1][1:3] == (RUN_SLUG, "")


def test_no_ping_key_means_no_hold(tmp_path, monkeypatch):
    """Without monitoring there is nothing to keep green, so do not sit."""
    _settings_, clock, pings = _clocked(monkeypatch, tmp_path, _et(HOLIDAY, 9, 25))
    settings = Settings(massive_api_key="test-key", data_root=tmp_path,
                        log_root=tmp_path / "logs")
    monkeypatch.setattr(wsjob.Settings, "load", lambda: settings)
    with pytest.raises(SystemExit):
        wsjob.main([])
    assert clock["now"] == _et(HOLIDAY, 9, 25)


def test_ctrl_c_during_the_hold_stops_it(tmp_path, monkeypatch):
    _settings_, clock, pings = _clocked(monkeypatch, tmp_path, _et(HOLIDAY, 9, 25))

    def interrupt(seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(wsjob, "_sleep", interrupt, raising=False)
    assert wsjob.main([]) == 0
    run = [suffix for _, slug, suffix, _ in pings if slug == RUN_SLUG]
    assert run == ["/start", ""]


# ---------------------------------------------------------------------------
# A restart after the window closes must not turn a failed capture green
#
# A failed capture exits 1 at the window end, and systemd restarts the unit
# 10 s later (Restart=on-failure). The restarted run finds the window closed.
# ---------------------------------------------------------------------------

REGULAR_DAY = date(2026, 11, 25)


def _run_suffixes(pings, since) -> list[str]:
    return [suffix for t, slug, suffix, _ in pings if slug == RUN_SLUG and t >= since]


def test_a_restart_after_a_failed_capture_does_not_turn_it_green(tmp_path, monkeypatch):
    _settings_, clock, pings = _clocked(monkeypatch, tmp_path, _et(REGULAR_DAY, 16, 30))
    monkeypatch.setattr(wsjob, "select_tickers", lambda *a, **k: ["O:SPY1"])
    monkeypatch.setattr(wsjob, "_capture", _fake_capture(clock, rows=0))
    assert wsjob.main([]) == 1
    assert _run_suffixes(pings, _et(REGULAR_DAY, 16, 30)) == ["/start", "/fail"]

    clock["now"] = restart = _et(REGULAR_DAY, 16, 35, 10)
    assert wsjob.main([]) == 0, "exit 0 so systemd stops restarting"
    assert _run_suffixes(pings, restart) == [], "no green ping, and no /start left hanging"


def test_a_restart_after_writer_errors_does_not_turn_it_green(tmp_path, monkeypatch):
    _settings_, clock, pings = _clocked(monkeypatch, tmp_path, _et(REGULAR_DAY, 16, 30))
    monkeypatch.setattr(wsjob, "select_tickers", lambda *a, **k: ["O:SPY1"])
    monkeypatch.setattr(wsjob, "_capture", _fake_capture(clock, rows=2))
    orig_open = wsjob.HourlyJsonlWriter._open
    attempts = {"n": 0}

    def flaky_open(self, hour):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OSError("disk full")
        orig_open(self, hour)

    monkeypatch.setattr(wsjob.HourlyJsonlWriter, "_open", flaky_open)
    assert wsjob.main([]) == 1

    clock["now"] = restart = _et(REGULAR_DAY, 16, 35, 10)
    assert wsjob.main([]) == 0
    assert _run_suffixes(pings, restart) == []


def test_a_rerun_after_a_good_capture_stays_green(tmp_path, monkeypatch):
    _settings_, clock, pings = _clocked(monkeypatch, tmp_path, _et(REGULAR_DAY, 16, 30))
    monkeypatch.setattr(wsjob, "select_tickers", lambda *a, **k: ["O:SPY1"])
    monkeypatch.setattr(wsjob, "_capture", _fake_capture(clock, rows=3))
    assert wsjob.main([]) == 0

    clock["now"] = rerun = _et(REGULAR_DAY, 17, 0)
    assert wsjob.main([]) == 0
    assert _run_suffixes(pings, rerun) == ["/start", ""]


def test_window_closed_with_no_capture_today_sends_no_green(tmp_path, monkeypatch):
    """Nothing ran today, so there is no success to report."""
    _settings_, clock, pings = _clocked(monkeypatch, tmp_path, _et(REGULAR_DAY, 17, 0))
    assert wsjob.main([]) == 0
    assert _run_suffixes(pings, _et(REGULAR_DAY, 0, 0)) == []
    log_dir = tmp_path / "logs" / wsjob.JOB / f"dt={REGULAR_DAY.isoformat()}"
    events = [json.loads(line)["event"]
              for path in log_dir.glob("*.log")
              for line in path.read_text(encoding="utf-8").splitlines()]
    assert "ws_window_closed_unsettled" in events, "the log must say why"


def test_the_latest_job_end_decides(tmp_path):
    """A good test run in the morning must not cover a failed run at 16:35."""
    log_dir = tmp_path / wsjob.JOB / f"dt={REGULAR_DAY.isoformat()}"
    log_dir.mkdir(parents=True)
    ok = {"event": "job_end", "job": wsjob.JOB, "ok": True}
    bad = {"event": "job_end", "job": wsjob.JOB, "ok": False}
    (log_dir / "1000.log").write_text(json.dumps(ok) + "\n", encoding="utf-8")
    (log_dir / "999.log").write_text("not json\n", encoding="utf-8")
    (log_dir / "2000.log").write_text(json.dumps(bad) + "\n", encoding="utf-8")
    logger = JsonlLogger(path=log_dir / "3000.log", echo=False)
    try:
        assert wsjob._ended_ok_today(logger) is False
        (log_dir / "10000.log").write_text(json.dumps(ok) + "\n", encoding="utf-8")
        assert wsjob._ended_ok_today(logger) is True, "numeric order, not text order"
    finally:
        logger.close()


@pytest.mark.parametrize("event", ["job_error", "job_interrupted"])
def test_a_later_crash_is_not_covered_by_an_earlier_good_run(tmp_path, event):
    """A crash logs job_error and no job_end. The good morning test run
    before it must not make the restart after the crash ping green."""
    log_dir = tmp_path / wsjob.JOB / f"dt={REGULAR_DAY.isoformat()}"
    log_dir.mkdir(parents=True)
    ok = {"event": "job_end", "job": wsjob.JOB, "ok": True}
    (log_dir / "1000.log").write_text(json.dumps(ok) + "\n", encoding="utf-8")
    (log_dir / "2000.log").write_text(
        json.dumps({"event": event, "job": wsjob.JOB, "error": "boom"}) + "\n",
        encoding="utf-8")
    logger = JsonlLogger(path=log_dir / "3000.log", echo=False)
    try:
        assert wsjob._ended_ok_today(logger) is False
    finally:
        logger.close()


def test_holiday_hold_is_skipped_for_a_duration_run(tmp_path, monkeypatch):
    """A short --duration-minutes test on a holiday exits at the gate."""
    _settings_, clock, pings = _clocked(monkeypatch, tmp_path, _et(HOLIDAY, 10, 0))
    with pytest.raises(SystemExit):
        wsjob.main(["--duration-minutes", "5"])
    assert clock["now"] == _et(HOLIDAY, 10, 0)
    assert not any(slug == ALIVE_SLUG for _, slug, _, _ in pings)
