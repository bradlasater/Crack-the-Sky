"""Tests for deploy/runner/job-started.sh, the self-hosted runner's hook.

The runner fails a job when this hook exits non-zero, so the hook is the
runner-side gate that keeps fork pull requests (and any other event or
repository) off the credentialed box.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK = REPO_ROOT / "deploy" / "runner" / "job-started.sh"
REPO = "bradlasater/Crack-the-Sky"


def _run(**env: str) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items()
            if k not in ("GITHUB_EVENT_NAME", "GITHUB_REPOSITORY")}
    return subprocess.run(
        ["bash", str(HOOK)], capture_output=True, text=True, check=False,
        timeout=30, env={**base, **env},
    )


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_allowed_events_pass(event: str) -> None:
    proc = _run(GITHUB_EVENT_NAME=event, GITHUB_REPOSITORY=REPO)
    assert proc.returncode == 0, proc.stderr
    assert f"allowed event '{event}'" in proc.stdout


@pytest.mark.parametrize(
    "event",
    ["pull_request", "pull_request_target", "pull_request_review", "issue_comment",
     "workflow_run", "repository_dispatch", "merge_group", "Push", "push ", ""],
)
def test_other_events_are_refused(event: str) -> None:
    proc = _run(GITHUB_EVENT_NAME=event, GITHUB_REPOSITORY=REPO)
    assert proc.returncode != 0
    assert "refusing this job" in proc.stderr
    assert "is not allowed" in proc.stderr


def test_a_missing_event_is_refused() -> None:
    proc = _run(GITHUB_REPOSITORY=REPO)
    assert proc.returncode != 0
    assert "event '<unset>' is not allowed" in proc.stderr


@pytest.mark.parametrize(
    "repo", ["someone/Crack-the-Sky", "bradlasater/other", "", "bradlasater/Crack-the-Sky-fork"],
)
def test_another_repository_is_refused(repo: str) -> None:
    proc = _run(GITHUB_EVENT_NAME="push", GITHUB_REPOSITORY=repo)
    assert proc.returncode != 0
    assert "expected 'bradlasater/Crack-the-Sky'" in proc.stderr


def test_a_missing_repository_is_refused() -> None:
    proc = _run(GITHUB_EVENT_NAME="schedule")
    assert proc.returncode != 0
    assert "repository is '<unset>'" in proc.stderr


def test_the_hook_is_executable() -> None:
    """The runner runs the file itself, so the mode must survive a checkout."""
    assert os.access(HOOK, os.X_OK)
