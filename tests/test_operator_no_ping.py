"""Operator scripts must never ping the production Healthchecks checks.

backfill.sh, refilter.sh and repair.sh start jobs by hand, and those jobs
read ./.env through Settings.load, which holds the production ping key. The
scripts export an empty HEALTHCHECKS_PING_KEY (and HEALTHCHECKS_PING_URL) so
that the environment, which beats .env, turns pings off.

Each script is copied into a scratch tree with a stub ``venv/bin/python``
and a .env that carries a key, so nothing real runs and nothing is sent.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DAY = "2026-08-25"
DOTENV_WITH_KEY = (
    "MASSIVE_API_KEY=k\n"
    "HEALTHCHECKS_PING_KEY=from-dotenv\n"
    "HEALTHCHECKS_PING_URL=https://hc.example.invalid/legacy\n"
)

STUB = """#!/usr/bin/env bash
printf '%s|%s|%s\\n' "${HEALTHCHECKS_PING_KEY-<unset>}" \\
    "${HEALTHCHECKS_PING_URL-<unset>}" "$*" >> "$STUB_LOG"
exit 0
"""


def _tree(tmp_path: Path, script: str) -> Path:
    wrap = tmp_path / "wrap"
    (wrap / "scripts").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "scripts" / script, wrap / "scripts" / script)
    py = wrap / "venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text(STUB, encoding="utf-8")
    py.chmod(0o755)
    (wrap / ".env").write_text(DOTENV_WITH_KEY, encoding="utf-8")
    return wrap


def _run(wrap: Path, tmp_path: Path, script: str, *args: str, **env: str) -> list[list[str]]:
    log = tmp_path / "stub.log"
    root = tmp_path / "root"
    part = root / "raw" / "flatfiles" / "trades_v1" / f"dt={DAY}"
    part.mkdir(parents=True, exist_ok=True)
    (part / f"{DAY}.csv.gz").write_bytes(b"x")
    proc = subprocess.run(
        ["bash", str(wrap / "scripts" / script), *args],
        capture_output=True, text=True, check=False, timeout=60,
        env={
            **os.environ,
            "STUB_LOG": str(log),
            "DATA_ROOT": str(root),
            "MIN_FREE_GB": "0",
            # A key in the caller's own environment must not get through either.
            "HEALTHCHECKS_PING_KEY": "from-environment",
            **env,
        },
    )
    assert proc.returncode == 0, proc.stderr
    return [line.split("|") for line in log.read_text().splitlines()]


BACKFILL_ENV = {"BACKFILL_PY": "venv/bin/python", "BACKFILL_SLEEP_S": "0"}


@pytest.mark.parametrize(
    ("script", "args", "env", "jobs"),
    [
        ("repair.sh", (DAY,), {},
         ["ingest.jobs.flatfile_pull", "ingest.jobs.reconcile", "ingest.jobs.coverage_audit"]),
        ("refilter.sh", (DAY, DAY), {}, ["ingest.jobs.flatfile_pull"]),
        ("backfill.sh", (DAY, DAY), {**BACKFILL_ENV, "BACKFILL_WORKERS": "1"},
         ["ingest.jobs.flatfile_pull"]),
        ("backfill.sh", (DAY, DAY), {**BACKFILL_ENV, "BACKFILL_WORKERS": "2"},
         ["ingest.jobs.flatfile_pull"]),
    ],
)
def test_jobs_started_by_operator_scripts_get_an_empty_ping_key(
    tmp_path: Path, script: str, args: tuple[str, ...], env: dict[str, str], jobs: list[str]
) -> None:
    wrap = _tree(tmp_path, script)
    calls = _run(wrap, tmp_path, script, *args, **env)
    assert [c[2].split()[1] for c in calls] == jobs
    for key, url, _ in calls:
        assert key == "", "an operator run would ping production Healthchecks"
        assert url == ""


def test_an_empty_ping_key_in_the_environment_beats_dotenv(tmp_path: Path) -> None:
    """The scripts rely on this: Settings.load lets a set-but-empty variable
    win over .env, and treats the empty key as "no pings". The URL must be
    emptied too, or a legacy URL in .env makes Settings.load exit 2.

    Run in a subprocess because conftest scrubs the ping key out of any .env
    parsed inside this test process.
    """
    (tmp_path / ".env").write_text(DOTENV_WITH_KEY, encoding="utf-8")
    code = (
        "from ingest.common.config import Settings\n"
        "print(repr(Settings.load().healthchecks_ping_key))\n"
    )
    base = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    base.pop("HEALTHCHECKS_PING_KEY", None)
    base.pop("HEALTHCHECKS_PING_URL", None)

    def load(**env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", code], cwd=tmp_path, capture_output=True,
            text=True, check=False, timeout=60, env={**base, **env},
        )

    assert load().stdout.strip() == "'from-dotenv'"
    blanked = load(HEALTHCHECKS_PING_KEY="", HEALTHCHECKS_PING_URL="")
    assert blanked.returncode == 0, blanked.stderr
    assert blanked.stdout.strip() == "None"
    assert load(HEALTHCHECKS_PING_KEY="").returncode == 2
