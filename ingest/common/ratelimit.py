"""Token bucket for outbound REST calls, shared by every job on the box.

The vendor publishes no ``X-RateLimit-*`` headers and the plan is nominally
unmetered, but the API *does* return 429 under burst. Measured 2026-08-31:
60 sequential requests completed in 12.9s (~4.6 req/s) with zero 429s, while
tight aggregate bursts did return 429.

``MassiveClient`` already retries 429 with exponential backoff
(``http_client.RETRYABLE_STATUS``); this bucket is what keeps it from getting
there once jobs run requests concurrently. It is deliberately a *shared*
limiter: the point is to bound total outbound rate, not per-thread rate.

"Shared" used to stop at the process boundary, which is not where the vendor's
429 counter stops. systemd timers run these jobs as separate processes and they
overlap constantly -- ``trades_watchlist`` occupies ~80% of every five-minute slot and
``snapshot_sweep`` fires straight through it -- so a 40 rps ceiling per process
was really an 80+ rps ceiling on the box, and the dataset that would pay for
the resulting throttling is ``option_snapshots``, the one that cannot be
re-pulled. :class:`SharedTokenBucket` puts the bucket in a small file under
``_meta/`` so every process on the box draws from the same tokens.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import threading
import time
from pathlib import Path

# Default ceiling. Rate and burst are set from different evidence, so they are
# deliberately no longer the same number.
#
# Sustained rate: probed 2026-09-03 after the close, paced GETs on /v3/trades
# for 15s per tier -- 40, 60, 80 and 100 rps all returned 0 x 429 with flat
# latency (p50 79-86ms, p95 182-209ms at every tier). The original 40 was set
# from a single sequential measurement and was far more conservative than the
# API required. 60 takes a useful part of that headroom without banking all of
# it: the probe ran with the market closed, when the vendor's own load is at
# its lowest, so the observed ceiling is an upper bound on the real one.
#
# Burst stays at 40. The 429s recorded on 2026-08-31 came from *tight
# aggregate bursts*, not from sustained pacing, which is the one shape this
# probe did not test. Keeping burst where it was means the extra allowance is
# spent as throughput and never as a spike.
#
# This is headroom, not the fix. trades_watchlist stopped saturating the
# bucket when it gained adaptive backoff (~3,700 requests a slot, down from
# 9,127); this exists so a heavy tape day has somewhere to go.
DEFAULT_RATE = float(os.environ.get("MASSIVE_MAX_RPS", "60"))
DEFAULT_BURST = float(os.environ.get("MASSIVE_BURST", "40"))

# Fraction of the bucket that low-priority callers may not touch.
#
# One shared allowance across the box is only half the answer: the jobs
# competing for it are not equal. option_snapshots cannot be backfilled --
# IV, greeks and open interest exist solely at the instant they are swept --
# while trades and bars can be re-pulled from S3 flat files years later. But
# trades_watchlist polls ~9,500 tickers and occupies roughly 80% of every
# five-minute slot, so on a first-come-first-served bucket the sweep queues
# behind the job whose data is replaceable.
#
# Priority is enforced by two mechanisms, because either alone leaves a hole.
#
#  1. A reserve. Low-priority callers stop drawing once the bucket falls to
#     RESERVE_FRACTION of burst, so tokens are already sitting there when a
#     sweep arrives -- covering the instant before it has registered any
#     demand.
#
#  2. A waiting claim. The reserve alone only protects the *first* burst: once
#     a sweep has drained it, every subsequent refill token is contended, and
#     a saturating trades job wins its share of them. A sweep paginates ~173
#     requests per chain pair, far more than the ~14 tokens a reserve holds,
#     so it would still end up queued. A normal-priority caller that has to
#     wait therefore stamps NORMAL_CLAIM_S into the shared state, and
#     low-priority callers decline to draw at all while that stamp is live.
#     Preemption, not just a floor.
#
# The claim is what makes this a sustained guarantee rather than a burst one,
# and it costs low-priority throughput only while a sweep is actually waiting
# -- outside those windows trades polling runs at the full rate.
RESERVE_FRACTION = float(os.environ.get("MASSIVE_PRIORITY_RESERVE", "0.35"))
# How long one unsatisfied normal-priority acquire holds off low-priority
# callers. Short, and continuously refreshed while it keeps waiting, so a job
# that dies mid-acquire cannot wedge the bucket for longer than this.
NORMAL_CLAIM_S = float(os.environ.get("MASSIVE_PRIORITY_CLAIM_S", "1.0"))
# Poll interval for a low-priority caller parked behind a live claim.
LOW_POLL_S = 0.02

LOW, NORMAL = "low", "normal"


class TokenBucket:
    """Thread-safe token bucket limiter.

    ``acquire()`` blocks until a token is available. Tokens refill
    continuously at ``rate`` per second up to ``burst``.
    """

    def __init__(self, rate: float = DEFAULT_RATE, burst: float | None = None) -> None:
        if rate <= 0:
            raise ValueError("rate must be positive")
        self.rate = rate
        self.burst = burst if burst is not None else rate
        self._tokens = self.burst
        self._updated = time.time()
        self._normal_claim = 0.0
        self._lock = threading.Lock()

    def acquire(self, tokens: float = 1.0, priority: str = NORMAL) -> float:
        """Block until ``tokens`` are available; return seconds spent waiting.

        ``priority=LOW`` callers stop drawing at :data:`RESERVE_FRACTION` of
        the burst, and stand aside entirely while a normal-priority caller is
        waiting. See the module docstring for why both are needed.
        """
        floor = self.burst * RESERVE_FRACTION if priority == LOW else 0.0
        waited = 0.0
        while True:
            with self._lock:
                now = time.time()
                self._tokens = min(
                    self.burst, self._tokens + (now - self._updated) * self.rate
                )
                self._updated = now
                if priority == LOW and now < self._normal_claim:
                    sleep_s = min(LOW_POLL_S, self._normal_claim - now)
                elif self._tokens - tokens >= floor:
                    self._tokens -= tokens
                    return waited
                else:
                    if priority != LOW:
                        # Hold off low-priority callers until this is served.
                        self._normal_claim = now + NORMAL_CLAIM_S
                    sleep_s = (tokens + floor - self._tokens) / self.rate
            time.sleep(sleep_s)
            waited += sleep_s


class SharedTokenBucket:
    """Token bucket whose state lives in a file, shared across processes.

    Same contract as :class:`TokenBucket`, but the tokens are held in a small
    JSON file guarded by ``flock``, so concurrent *processes* -- not just
    concurrent threads -- draw from one allowance.

    Degradation is deliberate: if the state file cannot be created or locked
    (read-only mount, exotic filesystem), this falls back to a private
    in-process bucket rather than failing the job. Rate limiting is a
    politeness mechanism, not a correctness one, and it must never be the
    reason a sweep does not happen.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        rate: float = DEFAULT_RATE,
        burst: float | None = None,
    ) -> None:
        if rate <= 0:
            raise ValueError("rate must be positive")
        self.rate = rate
        self.burst = burst if burst is not None else rate
        self.path = Path(path)
        self._local = TokenBucket(rate, self.burst)
        self._degraded = False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            self._degraded = True

    def _read(self, fh) -> tuple[float, float, float]:
        """``(tokens, updated, normal_claim)``; defaults on a corrupt file."""
        fh.seek(0)
        raw = fh.read()
        if not raw:
            return self.burst, time.time(), 0.0
        try:
            state = json.loads(raw)
            return (
                float(state["tokens"]),
                float(state["updated"]),
                float(state.get("normal_claim", 0.0)),
            )
        except (ValueError, KeyError, TypeError):
            return self.burst, time.time(), 0.0

    def _write(self, fh, tokens: float, updated: float, normal_claim: float) -> None:
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps({
            "tokens": tokens, "updated": updated, "normal_claim": normal_claim,
        }))
        fh.flush()

    def acquire(self, tokens: float = 1.0, priority: str = NORMAL) -> float:
        """Block until ``tokens`` are available; return seconds spent waiting."""
        if self._degraded:
            return self._local.acquire(tokens, priority)
        floor = self.burst * RESERVE_FRACTION if priority == LOW else 0.0
        waited = 0.0
        while True:
            try:
                with open(self.path, "a+", encoding="utf-8") as fh:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                    try:
                        have, updated, claim = self._read(fh)
                        now = time.time()
                        # A clock that jumped backwards must not mint tokens
                        # nor freeze the bucket forever.
                        elapsed = max(0.0, min(now - updated, self.burst / self.rate))
                        have = min(self.burst, have + elapsed * self.rate)
                        # Likewise a claim stamped by a clock far ahead of ours
                        # must not park low-priority callers indefinitely.
                        claim = min(claim, now + NORMAL_CLAIM_S)
                        if priority == LOW and now < claim:
                            self._write(fh, have, now, claim)
                            sleep_s = min(LOW_POLL_S, claim - now)
                        elif have - tokens >= floor:
                            self._write(fh, have - tokens, now, claim)
                            return waited
                        else:
                            if priority != LOW:
                                claim = now + NORMAL_CLAIM_S
                            self._write(fh, have, now, claim)
                            sleep_s = (tokens + floor - have) / self.rate
                    finally:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError as exc:
                if exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM, errno.ENOSYS):
                    self._degraded = True
                    return self._local.acquire(tokens, priority)
                raise
            # Slept outside the lock, so other processes make progress.
            time.sleep(sleep_s)
            waited += sleep_s


_default_lock = threading.Lock()
_default: TokenBucket | SharedTokenBucket | None = None

# Where the cross-process bucket keeps its tokens. Under DATA_ROOT so it lives
# beside the rest of the box's mutable state; MASSIVE_RATELIMIT_STATE overrides
# it, and MASSIVE_RATELIMIT_SHARED=0 opts back out to per-process behaviour.
DEFAULT_STATE_PATH = "_meta/ratelimit.json"


def _shared_enabled() -> bool:
    return os.environ.get("MASSIVE_RATELIMIT_SHARED", "1").strip().lower() not in (
        "0", "false", "no", ""
    )


def _state_path() -> Path:
    override = os.environ.get("MASSIVE_RATELIMIT_STATE")
    if override:
        return Path(override)
    data_root = os.environ.get("DATA_ROOT", "/data/massive")
    return Path(data_root) / DEFAULT_STATE_PATH


def default_bucket() -> TokenBucket | SharedTokenBucket:
    """Lazily-built bucket sized from ``MASSIVE_MAX_RPS``.

    Cross-process by default: every job on the box shares one allowance, which
    is what the vendor actually meters. Set ``MASSIVE_RATELIMIT_SHARED=0`` for
    the old per-process behaviour.
    """
    global _default
    with _default_lock:
        if _default is None:
            if _shared_enabled():
                _default = SharedTokenBucket(_state_path(), DEFAULT_RATE, DEFAULT_BURST)
            else:
                _default = TokenBucket(DEFAULT_RATE, DEFAULT_BURST)
        return _default


def reset_default_bucket() -> None:
    """Drop the memoised bucket (tests, and any process that re-reads config)."""
    global _default
    with _default_lock:
        _default = None
