#!/usr/bin/env bash
# Run one job under its non-blocking lock, and say so when a run is skipped.
#
# `flock -n` drops an overlapping run silently, so a skip is logged here as
# job_skipped. The lock is taken on fd 9 *before* the command runs, and
# `flock -n -E 99` is used only on that acquire: 99 is contention. Never wrap
# the command itself, or its own exit 99 is swallowed to 0.
# See docs/decisions/timers-and-job-locks.md.
#
# BLAS threads are pinned to 8 because the SVI fit is not reproducible at a
# different count. All writers must agree; tests/test_thread_pin.py checks it.
# `:=` only fills a variable that is not already set, so a count set in .env
# (the units load it through EnvironmentFile) or by the caller wins.
# See docs/decisions/blas-thread-pin.md.
: "${OMP_NUM_THREADS:=8}"
: "${OPENBLAS_NUM_THREADS:=8}"
: "${MKL_NUM_THREADS:=8}"
: "${NUMEXPR_NUM_THREADS:=8}"
: "${VECLIB_MAXIMUM_THREADS:=8}"
export OMP_NUM_THREADS OPENBLAS_NUM_THREADS MKL_NUM_THREADS \
       NUMEXPR_NUM_THREADS VECLIB_MAXIMUM_THREADS

# Usage:  bash scripts/cronjob.sh <job-name> <command> [args...]
set -uo pipefail

if [ "$#" -lt 2 ]; then
  echo "usage: cronjob.sh <job-name> <command> [args...]" >&2
  exit 2
fi

JOB="$1"
shift
# Locks live in a directory only this user can write, never in /tmp.
# XDG_RUNTIME_DIR is used only when this user owns it: a plain `su` keeps the
# previous user's value. A shell without it (cron, `su`, some ssh commands)
# finds /run/user/<uid> directly and so shares the timer's lock.
# Changing this path lets a hand run and a timer run overlap during the deploy:
# deploy between sessions. See docs/decisions/timers-and-job-locks.md.
# CTS_UID_RUN_DIR exists only so tests can point this step at a tmp dir.
_uid_run="${CTS_UID_RUN_DIR:-/run/user/$(id -u)}"
if [ -n "${XDG_RUNTIME_DIR:-}" ] && [ -d "$XDG_RUNTIME_DIR" ] && [ -O "$XDG_RUNTIME_DIR" ]; then
  LOCK_DIR="$XDG_RUNTIME_DIR/locks"
elif [ -d "$_uid_run" ] && [ -O "$_uid_run" ]; then
  LOCK_DIR="$_uid_run/locks"
else
  LOCK_DIR="$HOME/.cache/crack-the-sky/locks"
fi
LOCK="$LOCK_DIR/massive-${JOB}.lock"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Python jobs ping from ingest.common.cli.run_job. Bash jobs (prune) do not,
# so this wrapper pings for a `bash *.sh` command. `bash -c` is left alone:
# that is how tests (and ad-hoc one-liners) invoke the lock, not a scheduled
# job. A skip does not ping -- the holder of the lock owns the in-flight run.
_is_shell_job=0
if [ "${1:-}" = "bash" ]; then
  case "${2:-}" in
    *.sh) _is_shell_job=1 ;;
  esac
fi

_load_env() {
  # Scheduled runs already have .env through EnvironmentFile; this covers a job
  # run by hand. Fill only variables that are unset. Empty-but-set must win so
  # tests cannot leak a real ping against production.
  # TZ_NAME/TRADES_CONCURRENCY are here because the jobs read them from
  # os.environ at import, not through Settings.
  local envf line key val
  envf="$REPO_ROOT/.env"
  [ -f "$envf" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      HEALTHCHECKS_PING_KEY=*|HEALTHCHECKS_BASE=*|TZ_NAME=*|TRADES_CONCURRENCY=*)
        key="${line%%=*}"
        if [ -n "${!key+x}" ]; then
          continue
        fi
        val="${line#*=}"
        val="${val%$'\r'}"
        val="${val#\"}"
        val="${val%\"}"
        val="${val#\'}"
        val="${val%\'}"
        export "$key=$val"
        ;;
    esac
  done < "$envf"
}

_hc_ping() {
  # $1 suffix (/start, /fail, or empty)  $2 optional body
  # Never fails the job: monitoring must not be able to fail the thing it
  # monitors, matching ingest.common.cli.ping.
  local suffix="${1:-}"
  local body="${2:-}"
  local base slug url
  [ -z "${HEALTHCHECKS_PING_KEY:-}" ] && return 0
  if ! command -v curl >/dev/null 2>&1; then
    echo "warning: healthcheck ping skipped: curl not found" >&2
    return 0
  fi
  base="${HEALTHCHECKS_BASE:-https://hc-ping.com}"
  base="${base%/}"
  slug="massive-$(printf '%s' "$JOB" | tr 'A-Z' 'a-z' | tr '_' '-')"
  url="${base}/${HEALTHCHECKS_PING_KEY}/${slug}${suffix}?create=1"
  curl -sS -m 5 -o /dev/null --data "$body" "$url" 2>/dev/null || \
    echo "warning: healthcheck ping failed" >&2
  return 0
}

# -m 700 applies only when mkdir creates the directory; the umask covers
# the cache-path parents it may create on the way.
if ! (umask 077 && mkdir -p -m 700 "$LOCK_DIR"); then
  echo "error: cannot create lock directory $LOCK_DIR" >&2
  exit 1
fi

# Hold the lock on this shell's fd 9, then run the command in this same
# process. The command's exit status cannot be confused with "lock not taken".
if ! exec 9>"$LOCK"; then
  echo "error: cannot open lock $LOCK" >&2
  exit 1
fi
flock -n -E 99 9
flock_rc=$?
if [ "$flock_rc" -eq 99 ]; then
  printf '{"ts":"%s","event":"job_skipped","job":"%s","reason":"previous run still holds %s"}\n' \
    "$(date -Is)" "$JOB" "$LOCK"
  exit 0
fi
if [ "$flock_rc" -ne 0 ]; then
  echo "error: flock failed with status $flock_rc (lock $LOCK)" >&2
  exit "$flock_rc"
fi

# Env loading runs for every job, not just shell jobs: the tuning variables
# must reach the Python command below, and a skipped run exits before this.
_load_env

if [ "$_is_shell_job" -eq 1 ]; then
  _hc_ping "/start"
fi

"$@"
rc=$?

if [ "$_is_shell_job" -eq 1 ]; then
  if [ "$rc" -eq 0 ]; then
    _hc_ping "" "$JOB ok"
  else
    _hc_ping "/fail" "$JOB exited $rc"
  fi
fi

exit "$rc"
