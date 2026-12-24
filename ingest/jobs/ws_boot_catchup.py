"""Resume the websocket capture after a mid-session boot.

``massive-ws-minute-bars.timer`` fires once, at 09:25 ET, and does not catch
up. ``massive-ws-boot-catchup.service`` runs this once per boot. It only
decides, then starts the ordinary capture unit, so the resumed run has the same
lock, restart budget, failure alert and logs as a scheduled one.

Do not start the capture unit on every boot instead: it pings Healthchecks, and
a night or weekend boot would page or clear a real failure.
See docs/decisions/websocket-capture-window.md.

Run: ``python -m ingest.jobs.ws_boot_catchup [--dry-run]``
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from ingest.common import market_gate
from ingest.common.config import Settings
from ingest.jobs.ws_minute_bars import (
    LIVENESS_HOLD_MARGIN,
    LIVENESS_LAST_TICK,
    WINDOW_START,
)

CAPTURE_UNIT = "massive-ws-minute-bars.service"


def capture_due(now: datetime, data_root: Path) -> bool:
    """True when the 09:25 run would still be up at ``now`` (ET)."""
    day = now.date()
    if not market_gate.is_weekday(day):
        return False
    if now < datetime.combine(day, WINDOW_START, tzinfo=market_gate.ET):
        return False  # the timer has not fired yet and will do so itself
    if market_gate.is_trading_day(day, data_root):
        return now < market_gate.option_capture_end_et(day, data_root)
    # Weekday holiday: no capture, but the job stays up to ping the liveness
    # check until its last tick (see ws_minute_bars._hold_liveness).
    last_tick = datetime.combine(day, LIVENESS_LAST_TICK, tzinfo=market_gate.ET)
    return now < last_tick + LIVENESS_HOLD_MARGIN


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m ingest.jobs.ws_boot_catchup``."""
    parser = argparse.ArgumentParser(prog="ws_boot_catchup")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the decision, start nothing")
    args = parser.parse_args(argv)

    now = market_gate.now_et()
    if not capture_due(now, Settings.load().data_root):
        print(f"{now.isoformat()}: outside the capture window, nothing to resume")
        return 0
    print(f"{now.isoformat()}: inside the capture window, "
          f"{'would start' if args.dry_run else 'starting'} {CAPTURE_UNIT}")
    if args.dry_run:
        return 0
    # --no-block: the capture is a oneshot that runs for hours. Starting a unit
    # that is already running is a no-op, so a race with the timer is harmless.
    return subprocess.run(
        ["systemctl", "--user", "start", "--no-block", CAPTURE_UNIT], check=False
    ).returncode


if __name__ == "__main__":
    sys.exit(main())
