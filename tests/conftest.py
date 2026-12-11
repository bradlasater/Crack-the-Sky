"""Shared pytest plumbing: repo-root import path and frozen-fixture loading.

All tests run fully offline, and the ``_offline`` autouse fixture below now
*enforces* that rather than trusting it: production credentials are scrubbed
from both the environment and any parsed .env, and any outbound socket
connection raises. Fixtures are frozen JSON captures of real API responses
(arrays truncated to <= 3 items).
"""

from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# market_gate reads TZ_NAME once, when it is imported, so the per-test pin
# below comes too late for it. Set it here, before any ingest import.
os.environ["TZ_NAME"] = "America/New_York"

from ingest.common import config, ratelimit  # noqa: E402 - needs REPO_ROOT on sys.path

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def load_fixture(name: str) -> Any:
    """Load a frozen JSON fixture payload by file name."""
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Offline enforcement
# ---------------------------------------------------------------------------
#
# The module docstring above has always claimed these tests run fully offline.
# It was not true: jobs resolve configuration from ``./.env`` (Settings.load
# defaults to it, and pricing.drift_check parses it directly), so a test that
# exercised a real ``main()`` from the repo root picked up the production
# HEALTHCHECKS_PING_KEY and posted genuine start/success/fail pings to
# hc-ping.com. tests/pricing/test_drift_check.py alone sent six per run, and
# the trailing /fail left the production "massive drift_check" check reading
# DOWN when nothing was wrong with it.
#
# Two layers below, because either alone would leave a hole: scrub the
# credentials so nothing can be addressed, and block the socket so nothing
# can leave the box even if some future code path finds a key another way.

# Secrets that must never reach a test. Scrubbed from both the process
# environment and any .env the code parses on its own.
_PRODUCTION_SECRETS = (
    "HEALTHCHECKS_PING_KEY",
    "HEALTHCHECKS_API_KEY",
    "HEALTHCHECKS_BASE",
    "MASSIVE_API_KEY",
    "IBKR_FLEX_TOKEN",
    "IBKR_ACCOUNT_ID",
    "IBKR_FLEX_QUERY_ID",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "MASSIVE_S3_ACCESS_KEY_ID",
    "MASSIVE_S3_SECRET_ACCESS_KEY",
    "DRIFT_ALERT_WEBHOOK",
)

# Paths and clock settings that change where a job reads and writes. The box
# runs pytest next to the live .env and /data/massive, so an unpinned
# DATA_ROOT or LOG_ROOT lets a test read real data or write real logs.
# Settings.load() also exports DATA_ROOT and LOG_ROOT with os.environ.setdefault,
# which outlives the test that called it; pinning them through monkeypatch
# means teardown puts back the value from before the test, whatever the test
# did in between.
_PINNED_TZ_NAME = "America/New_York"


class OfflineTestViolation(AssertionError):
    """A test tried to open a connection to something outside the box."""


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path) -> None:
    """Scrub credentials, pin data paths and the clock zone, block the network."""
    for name in _PRODUCTION_SECRETS:
        monkeypatch.delenv(name, raising=False)

    data_root = tmp_path / "data_root"
    monkeypatch.setenv("DATA_ROOT", str(data_root))
    monkeypatch.setenv("LOG_ROOT", str(data_root / "logs"))
    monkeypatch.setenv("TZ_NAME", _PINNED_TZ_NAME)

    # The shared rate-limit bucket is file-backed and defaults under DATA_ROOT;
    # keep tests out of the box's real state.
    monkeypatch.setenv("MASSIVE_RATELIMIT_STATE", str(tmp_path / "ratelimit.json"))
    ratelimit.reset_default_bucket()

    real_parse = config._parse_env_file

    def _scrubbed(path: Path) -> dict[str, str]:
        values = real_parse(path)
        for name in _PRODUCTION_SECRETS:
            values.pop(name, None)
        return values

    monkeypatch.setattr(config, "_parse_env_file", _scrubbed)

    def _check_address(sock: socket.socket, address: Any) -> None:
        # Only IP sockets can leave the box; AF_UNIX path addresses,
        # AF_NETLINK, etc. are local by construction.
        if sock.family not in (socket.AF_INET, socket.AF_INET6):
            return
        host = address[0] if isinstance(address, tuple) else address
        if isinstance(host, str) and host not in ("localhost", "127.0.0.1", "::1"):
            raise OfflineTestViolation(
                f"outbound connection to {host!r} attempted in a test; "
                "monkeypatch the client instead of reaching the network"
            )

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def _blocked(self, address, *args, **kwargs):
        _check_address(self, address)
        return real_connect(self, address, *args, **kwargs)

    # connect_ex reports refusal as an errno instead of raising, which would
    # silently degrade a client to "host unreachable" without this.
    def _blocked_ex(self, address, *args, **kwargs):
        _check_address(self, address)
        return real_connect_ex(self, address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked_ex)
