"""scripts/cronjob.sh: lock skip vs the wrapped command's own exit status.

The wrapper used to run `flock -n -E 99` around the command, so a command
that exited 99 was logged as job_skipped and swallowed to 0. The lock is
now taken on fd 9 before the command runs: contention is flock's `-E 99`
on that fd, other flock errors stay nonzero, and the command's own 99 is
preserved.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
CRONJOB = REPO / "scripts" / "cronjob.sh"


@pytest.fixture(autouse=True)
def _runtime_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every run gets its own XDG_RUNTIME_DIR, so locks stay in tmp_path."""
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))
    return xdg


def _lock(job: str) -> Path:
    return Path(os.environ["XDG_RUNTIME_DIR"]) / "locks" / f"massive-{job}.lock"


def _job_name() -> str:
    return "cjtest_" + uuid.uuid4().hex[:12]


def _run(
    job: str, *command: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(
        ["bash", str(CRONJOB), job, *command],
        capture_output=True,
        text=True,
        env=merged,
        timeout=30,
    )


def test_command_exit_99_is_not_a_skip() -> None:
    job = _job_name()
    result = _run(job, "bash", "-c", "exit 99")
    assert result.returncode == 99
    assert "job_skipped" not in result.stdout


def test_command_exit_1_is_preserved() -> None:
    job = _job_name()
    result = _run(job, "bash", "-c", "exit 1")
    assert result.returncode == 1
    assert "job_skipped" not in result.stdout


def test_command_exit_0_is_success() -> None:
    job = _job_name()
    result = _run(job, "true")
    assert result.returncode == 0
    assert "job_skipped" not in result.stdout


def test_lock_open_failure_is_not_a_skip() -> None:
    job = _job_name()
    lock = _lock(job)
    lock.mkdir(parents=True)
    try:
        result = _run(job, "true")
        assert result.returncode != 0
        assert "job_skipped" not in result.stdout
        assert "cannot open lock" in result.stderr
    finally:
        lock.rmdir()


def test_flock_operational_error_is_not_a_skip(tmp_path: Path) -> None:
    job = _job_name()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    flock = bin_dir / "flock"
    flock.write_text("#!/bin/bash\nexit 2\n")
    flock.chmod(0o755)
    result = _run(job, "true", env={"PATH": f"{bin_dir}:{os.environ['PATH']}"})
    assert result.returncode == 2
    assert "job_skipped" not in result.stdout
    assert "flock failed with status 2" in result.stderr


def test_lock_held_logs_skip_and_exits_0() -> None:
    job = _job_name()
    lock = _lock(job)
    lock.parent.mkdir(mode=0o700)
    holder = subprocess.Popen(
        ["bash", "-c", f"exec 9>'{lock}'; flock 9; printf 'HELD\\n'; sleep 60"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        line = holder.stdout.readline()
        assert line.strip() == "HELD", f"lock holder failed: {line!r}"
        result = _run(job, "true")
        assert result.returncode == 0
        assert '"event":"job_skipped"' in result.stdout
        assert job in result.stdout
    finally:
        holder.kill()
        holder.wait(timeout=5)


def _fake_curl(tmp_path: Path) -> tuple[str, Path]:
    log = tmp_path / "curl.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(f"#!/bin/bash\nprintf '%s\\n' \"$*\" >> '{log}'\nexit 0\n")
    curl.chmod(0o755)
    return str(bin_dir), log


def _sh(tmp_path: Path, rc: int) -> Path:
    script = tmp_path / "job.sh"
    script.write_text(f"#!/bin/bash\nexit {rc}\n")
    script.chmod(0o755)
    return script


def test_bash_script_job_pings_start_then_success(tmp_path: Path) -> None:
    job = _job_name()
    bin_dir, log = _fake_curl(tmp_path)
    script = _sh(tmp_path, 0)
    result = _run(
        job,
        "bash",
        str(script),
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HEALTHCHECKS_PING_KEY": "KEY",
            "HEALTHCHECKS_BASE": "https://hc.example.internal/ping",
        },
    )
    assert result.returncode == 0
    lines = log.read_text().splitlines()
    assert len(lines) == 2, lines
    slug = "massive-" + job.replace("_", "-")
    assert f"https://hc.example.internal/ping/KEY/{slug}/start?create=1" in lines[0]
    assert f"https://hc.example.internal/ping/KEY/{slug}?create=1" in lines[1]


def test_bash_script_job_pings_fail_on_nonzero(tmp_path: Path) -> None:
    job = _job_name()
    bin_dir, log = _fake_curl(tmp_path)
    script = _sh(tmp_path, 3)
    result = _run(
        job,
        "bash",
        str(script),
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HEALTHCHECKS_PING_KEY": "KEY",
            "HEALTHCHECKS_BASE": "https://hc.example.internal/ping",
        },
    )
    assert result.returncode == 3
    lines = log.read_text().splitlines()
    assert len(lines) == 2, lines
    slug = "massive-" + job.replace("_", "-")
    assert f"/{slug}/start?create=1" in lines[0]
    assert f"/{slug}/fail?create=1" in lines[1]


def test_wrapper_loads_healthchecks_from_dotenv(tmp_path: Path) -> None:
    """A run outside systemd gets no EnvironmentFile; the wrapper reads .env."""
    job = _job_name()
    bin_dir, log = _fake_curl(tmp_path)
    wrapper_root = tmp_path / "wrap"
    scripts = wrapper_root / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(CRONJOB, scripts / "cronjob.sh")
    (wrapper_root / ".env").write_text(
        "HEALTHCHECKS_PING_KEY=KEY\nHEALTHCHECKS_BASE=https://hc.example.internal/ping\n"
    )
    script = _sh(tmp_path, 0)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    env.pop("HEALTHCHECKS_PING_KEY", None)
    env.pop("HEALTHCHECKS_BASE", None)
    result = subprocess.run(
        ["bash", str(scripts / "cronjob.sh"), job, "bash", str(script)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    lines = log.read_text().splitlines()
    assert len(lines) == 2, lines
    slug = "massive-" + job.replace("_", "-")
    assert f"https://hc.example.internal/ping/KEY/{slug}/start?create=1" in lines[0]
    assert f"https://hc.example.internal/ping/KEY/{slug}?create=1" in lines[1]


def test_wrapper_loads_tuning_vars_from_dotenv(tmp_path: Path) -> None:
    """TZ_NAME/TRADES_CONCURRENCY are read at module import, so cron must
    export them from .env before the command starts (systemd does it via
    EnvironmentFile). Set-but-empty in the real environment still wins."""
    job = _job_name()
    wrapper_root = tmp_path / "wrap"
    scripts = wrapper_root / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(CRONJOB, scripts / "cronjob.sh")
    (wrapper_root / ".env").write_text(
        "TZ_NAME=Europe/London\nTRADES_CONCURRENCY=16\n"
    )
    env = os.environ.copy()
    env.pop("TZ_NAME", None)
    env.pop("TRADES_CONCURRENCY", None)
    result = subprocess.run(
        [
            "bash",
            str(scripts / "cronjob.sh"),
            job,
            "bash",
            "-c",
            'printf "%s %s\\n" "$TZ_NAME" "$TRADES_CONCURRENCY"',
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "Europe/London 16"


def test_bash_c_does_not_ping(tmp_path: Path) -> None:
    """`bash -c` is how tests take the lock, not a scheduled shell job."""
    job = _job_name()
    bin_dir, log = _fake_curl(tmp_path)
    result = _run(
        job,
        "bash",
        "-c",
        "exit 0",
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HEALTHCHECKS_PING_KEY": "KEY",
        },
    )
    assert result.returncode == 0
    assert not log.exists()


def test_python_job_does_not_get_wrapper_ping(tmp_path: Path) -> None:
    job = _job_name()
    bin_dir, log = _fake_curl(tmp_path)
    result = _run(
        job,
        "true",
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HEALTHCHECKS_PING_KEY": "KEY",
        },
    )
    assert result.returncode == 0
    assert not log.exists()


def test_skip_does_not_ping(tmp_path: Path) -> None:
    job = _job_name()
    lock = _lock(job)
    lock.parent.mkdir(mode=0o700)
    bin_dir, log = _fake_curl(tmp_path)
    script = _sh(tmp_path, 0)
    holder = subprocess.Popen(
        ["bash", "-c", f"exec 9>'{lock}'; flock 9; printf 'HELD\\n'; sleep 60"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "HELD"
        result = _run(
            job,
            "bash",
            str(script),
            env={
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "HEALTHCHECKS_PING_KEY": "KEY",
            },
        )
        assert result.returncode == 0
        assert '"event":"job_skipped"' in result.stdout
        assert not log.exists()
    finally:
        holder.kill()
        holder.wait(timeout=5)


def test_wrapper_slug_matches_python_healthcheck_slug() -> None:
    from ingest.common.cli import healthcheck_slug

    assert healthcheck_slug("prune") == "massive-prune"
    assert healthcheck_slug("snapshot_sweep") == "massive-snapshot-sweep"


def test_lock_lives_in_a_private_runtime_dir(_runtime_dir: Path) -> None:
    """A predictable name in world-writable /tmp let any local user hold the
    lock first and make every run of the job skip."""
    job = _job_name()
    result = _run(job, "true")
    assert result.returncode == 0, result.stderr
    locks = _runtime_dir / "locks"
    assert (locks / f"massive-{job}.lock").is_file()
    assert stat.S_IMODE(locks.stat().st_mode) == 0o700
    assert not Path(f"/tmp/massive-{job}.lock").exists()


def test_lock_falls_back_to_the_cache_dir(tmp_path: Path) -> None:
    job = _job_name()
    home = tmp_path / "home"
    home.mkdir()
    env = os.environ.copy()
    env.pop("XDG_RUNTIME_DIR", None)
    env["HOME"] = str(home)
    env["CTS_UID_RUN_DIR"] = str(tmp_path / "no-run-user-dir")
    result = subprocess.run(
        ["bash", str(CRONJOB), job, "true"],
        capture_output=True, text=True, env=env, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    locks = home / ".cache" / "crack-the-sky" / "locks"
    assert (locks / f"massive-{job}.lock").is_file()
    assert stat.S_IMODE(locks.stat().st_mode) == 0o700
    assert not Path(f"/tmp/massive-{job}.lock").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root owns every directory")
@pytest.mark.parametrize("runtime_dir", ["/", "/nonexistent-crack-the-sky-runtime"])
def test_a_runtime_dir_this_user_does_not_own_is_not_used(
    tmp_path: Path, runtime_dir: str
) -> None:
    """A plain `su` keeps the previous user's XDG_RUNTIME_DIR. Locks there
    would fail to open, or not be shared with the timer's runs."""
    job = _job_name()
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "XDG_RUNTIME_DIR": runtime_dir, "HOME": str(home),
           "CTS_UID_RUN_DIR": str(tmp_path / "no-run-user-dir")}
    result = subprocess.run(
        ["bash", str(CRONJOB), job, "true"],
        capture_output=True, text=True, env=env, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    lock = home / ".cache" / "crack-the-sky" / "locks" / f"massive-{job}.lock"
    assert lock.is_file()


def test_lock_uses_the_uid_run_dir_when_xdg_runtime_dir_is_unset(tmp_path: Path) -> None:
    """A shell without XDG_RUNTIME_DIR (cron, `su`, some ssh commands) must
    still share the timer's lock, so /run/user/<uid> comes before the cache."""
    job = _job_name()
    home = tmp_path / "home"
    home.mkdir()
    run_dir = tmp_path / "run-user"
    run_dir.mkdir()
    env = os.environ.copy()
    env.pop("XDG_RUNTIME_DIR", None)
    env["HOME"] = str(home)
    env["CTS_UID_RUN_DIR"] = str(run_dir)
    result = subprocess.run(
        ["bash", str(CRONJOB), job, "true"],
        capture_output=True, text=True, env=env, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert (run_dir / "locks" / f"massive-{job}.lock").is_file()
    assert not (home / ".cache" / "crack-the-sky").exists()
