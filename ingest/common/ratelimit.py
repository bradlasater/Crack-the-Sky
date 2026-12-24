"""Token bucket for outbound REST calls, shared by every job on the box.

The vendor publishes no ``X-RateLimit-*`` headers but does return 429 under
burst. ``MassiveClient`` retries a 429 (``http_client.RETRYABLE_STATUS``); this
bucket keeps it from getting there. It bounds the *total* outbound rate, across
threads and processes: :class:`SharedTokenBucket` keeps the tokens in a small
file under ``_meta/``, because the vendor counts per account and the jobs
overlap. The numbers below and the priority rule are explained in
docs/decisions/shared-rate-limit.md.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import threading
import time
from pathlib import Path

# Default ceiling. 60 rps sustained was probed with zero 429s up to 100 rps.
# Burst stays at 40: the 429s that did happen came from tight bursts, which the
# probe did not test. Raise the two separately.
DEFAULT_RATE = float(os.environ.get("MASSIVE_MAX_RPS", "60"))
DEFAULT_BURST = float(os.environ.get("MASSIVE_BURST", "40"))

# Fraction of the bucket that low-priority callers may not touch, because
# option_snapshots cannot be pulled again and trades and bars can.
#
# Priority needs both mechanisms. The reserve covers only the first burst; after
# that every refill token is contended. So a normal-priority caller that has to
# wait also stamps NORMAL_CLAIM_S into the shared state, and low-priority
# callers do not draw at all while the stamp is live.
# See docs/decisions/shared-rate-limit.md.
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
        waiting.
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

    Same contract as :class:`TokenBucket`, with the tokens in a small JSON file
    guarded by ``flock``. If the file cannot be created or locked, this falls
    back to a private in-process bucket: rate limiting must never be the reason
    a sweep does not happen.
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
