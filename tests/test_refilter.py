"""Tests for scripts/refilter.sh.

The script calls ``venv/bin/python`` relative to the repo root, so each test
copies it into a scratch tree with a stub ``venv/bin/python`` that records
the environment the job would see. Nothing real is pulled or rewritten.

Requires GNU coreutils (date -d/-I, df -BG) and bash 4+, like backfill.sh.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "refilter.sh"
DAY = "2026-08-25"

STUB = """#!/usr/bin/env bash
printf '%s|%s|%s\\n' "${DATA_ROOT-<unset>}" "${HEALTHCHECKS_PING_KEY-<unset>}" "$*" \
    >> "$STUB_LOG"
exit "${STUB_RC:-0}"
"""


def _tree(tmp_path: Path, dotenv: str | None = None) -> Path:
    wrap = tmp_path / "wrap"
    (wrap / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, wrap / "scripts" / "refilter.sh")
    py = wrap / "venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text(STUB, encoding="utf-8")
    py.chmod(0o755)
    if dotenv is not None:
        (wrap / ".env").write_text(dotenv, encoding="utf-8")
    return wrap


def _raw(root: Path, day: str = DAY) -> None:
    part = root / "raw" / "flatfiles" / "trades_v1" / f"dt={day}"
    part.mkdir(parents=True)
    (part / f"{day}.csv.gz").write_bytes(b"x")


def _run(wrap: Path, tmp_path: Path, **env: str | None) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    log = tmp_path / "stub.log"
    merged = {**os.environ, "STUB_LOG": str(log), "MIN_FREE_GB": "0"}
    merged.pop("DATA_ROOT", None)
    for key, val in env.items():
        if val is None:
            merged.pop(key, None)
        else:
            merged[key] = val
    proc = subprocess.run(
        ["bash", str(wrap / "scripts" / "refilter.sh"), DAY, DAY],
        capture_output=True, text=True, check=False, timeout=60, env=merged,
    )
    calls = [line.split("|") for line in log.read_text().splitlines()] if log.exists() else []
    return proc, calls


def test_exported_data_root_beats_dotenv(tmp_path: Path) -> None:
    """A staging run must check, and refilter, the root it was given."""
    staging = tmp_path / "staging"
    _raw(staging)
    wrap = _tree(tmp_path, dotenv=f"DATA_ROOT={tmp_path / 'production'}\n")
    proc, calls = _run(wrap, tmp_path, DATA_ROOT=str(staging))
    assert proc.returncode == 0, proc.stderr
    assert len(calls) == 1, proc.stdout
    assert calls[0][0] == str(staging)
    assert "--date 2026-08-25 --replace --force" in calls[0][2]


def test_dotenv_data_root_is_passed_to_the_job(tmp_path: Path) -> None:
    """Without an exported DATA_ROOT the job fell back to its own default
    root while the script checked raw files under the .env one."""
    root = tmp_path / "from-dotenv"
    _raw(root)
    wrap = _tree(tmp_path, dotenv=f"DATA_ROOT={root}\n")
    proc, calls = _run(wrap, tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert [c[0] for c in calls] == [str(root)]


@pytest.mark.parametrize("quote", ['"', "'"])
def test_a_quoted_dotenv_data_root_is_unquoted(tmp_path: Path, quote: str) -> None:
    """Settings.load strips quotes; the exported value now beats .env in the
    job, so the script must strip them too (and a CRLF line ending)."""
    root = tmp_path / "quoted root"
    _raw(root)
    wrap = _tree(tmp_path, dotenv=f"DATA_ROOT=/old\nDATA_ROOT={quote}{root}{quote}\r\n")
    proc, calls = _run(wrap, tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert [c[0] for c in calls] == [str(root)]


def test_a_date_without_a_raw_file_is_skipped(tmp_path: Path) -> None:
    wrap = _tree(tmp_path)
    proc, calls = _run(wrap, tmp_path, DATA_ROOT=str(tmp_path / "empty"))
    assert proc.returncode == 0, proc.stderr
    assert calls == []
    assert "1 skipped" in proc.stdout


def test_a_failed_date_makes_the_run_incomplete(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _raw(root)
    wrap = _tree(tmp_path)
    proc, _ = _run(wrap, tmp_path, DATA_ROOT=str(root), STUB_RC="1")
    assert proc.returncode == 1
    assert "failed: 2026-08-25" in proc.stderr
