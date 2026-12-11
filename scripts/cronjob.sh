#!/usr/bin/env bash
# Run one job under its non-blocking lock, and say so when a run is skipped.
#
# `flock -n` drops a run that would overlap the previous one, which is the
# behaviour we want -- but it drops it *silently*, exiting 1 with no output.
# On 2026-09-02 six scheduled trades_watchlist runs were discarded that way
# (14:10, 14:30, 14:50, 15:15, 15:25, 15:35 UTC) and nothing anywhere recorded
# it: cron.log showed a clean run every five minutes with gaps you had to
# diff against the schedule to notice. A job with no headroom left is exactly
# the thing that should be visible before it becomes a job that stops.
#
# The lock is taken on fd 9 *before* the command runs, so a command that
# exits 99 is no longer logged as job_skipped. `flock -n -E 99` is used
# only on that fd acquire: 99 is contention, other flock failures stay
# nonzero. Wrapping the command itself with `flock -n -E 99` used to
# swallow a real exit 99 to 0.
#
# BLAS threads are pinned because the SVI fit is not reproducible without it.
# Same code, same inputs, 1 thread against 8, on 2026-09-04: 397 of 720
# vol_surface values moved, svi_rho by up to 2.24e-03 relative, while
# rms_error moved less than 1e-09 -- the optimiser lands elsewhere in an
# equally good basin. A parameter set that depends on how busy the box was is
# one the backtester cannot reproduce and a rebuild cannot be diffed against.
#
# Eight rather than one. Reproducibility is what the pin buys and any fixed
# count buys it, so the value is free to be chosen on solver behaviour -- and
# 1 was never chosen at all, it was the fallback this line happened to carry.
# Measured 2026-09-08, rebuilding the whole archive at each count: at 1 thread
# 27 of the 660 sessions that fit cleanly at 8 instead trip the butterfly or
# calendar arbitrage guard, and 8 of those 27 land with svi_b at its upper
# bound of 10 -- the solve hit the boundary rather than finding a fit. Eight
# keeps those sessions and costs nothing measurable elsewhere. The count is
# explicit, so OpenBLAS partitions the same way whatever else the box is
# doing; it is a thread count, not a core count, and does not become
# machine-dependent on a smaller host. Element-wise numpy (the CRR trees in
# drift_check) does not go through BLAS, so this costs the other jobs nothing.
# `:=` only fills a variable that is not already set, so an override wins.
# The units load .env through EnvironmentFile, so a count set there (or in the
# caller's environment) beats this fallback: scheduled runs get 8 unless .env
# sets a different value.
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
# Locks live in a directory only this user can write. In world-writable /tmp,
# under a predictable name, another local user could create or hold the file
# first and make every run of the job skip. XDG_RUNTIME_DIR (/run/user/<uid>)
# is set for systemd user services and for login sessions. It is used only
# when this user owns it: a plain `su` keeps the previous user's value, and
# locks there would fail or not be shared. If it is not usable, the script
# tries /run/user/<uid> directly, then the cache path.
# Changing this path moves the lock: during the deploy, a job run by hand and
# a timer run could take different lock files and overlap. Deploy between
# sessions, when no job is running. A shell without XDG_RUNTIME_DIR (cron,
# `su`, some ssh commands) still finds /run/user/<uid> directly, so a job run
# by hand there shares the timer's lock.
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
  # The generated units set EnvironmentFile, so a scheduled run already has
  # .env; this covers the path that does not, which is a job run by hand
  # through this wrapper (and, until 2026-09-10, the crontab, which does not
  # source .env at all). Fill only variables that are unset. Empty-but-set
  # must win so tests cannot leak a real ping against production.
  # TZ_NAME/TRADES_CONCURRENCY ride along because the jobs read them from
  # os.environ at module import (ingest/common/market_gate.py,
  # ingest/jobs/trades_watchlist.py): without this, a value set in .env would
  # apply under systemd but silently not to a hand-run job.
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
