#!/usr/bin/env bash
# backfill.sh START_DATE END_DATE — loop flatfile_pull over a date range.
#
# Resume-safe: a date is "done" once the manifest records all three datasets
# for it with rows_kept > 0 (the same rows_kept-aware index prune_raw.sh
# builds), so this can be killed and restarted freely. A date whose entries
# all parsed to zero rows is NOT done and is re-pulled, not skipped forever.
# Weekends/holidays are skipped by the job's market gate (quiet exit 0).
# Dates outside the plan's history window log flatfile_not_entitled and are
# skipped, not fatal. A date whose pull fails does not stop the batch, but the
# failed dates are listed at the end and the script exits 1, so a partial
# backfill never reports "done".
#
# Runs NEWEST-FIRST by default. If the run is interrupted you keep the recent
# history, which is what a 5-45 day horizon model actually needs.
#
# Dates are independent, so the pull runs BACKFILL_WORKERS-wide in parallel
# (default 4; 1 restores the old serial loop). Manifest writes are
# flock-serialized inside flatfile_pull, so concurrent workers cannot corrupt
# _meta/flatfile_manifest.json. Parallelism belongs here, not in the live
# jobs: day-to-day ingest is vendor-rate-bound (one shared bucket, 60 rps
# sustained and 40 burst by default; see ingest/common/ratelimit.py), only
# backfills are compute/wait-bound.
#
#   bash scripts/backfill.sh 2022-08-15 2026-08-27
#   MIN_FREE_GB=150 BACKFILL_ORDER=oldest BACKFILL_WORKERS=8 bash scripts/backfill.sh ...
#
# Do not run this in a terminal you will close:
#   systemd-run --user --unit=massive-backfill \
#       bash scripts/backfill.sh 2022-08-15 2026-08-27
set -euo pipefail
cd "$(dirname "$0")/.."

if [ $# -ne 2 ]; then
    echo "usage: $0 START_DATE END_DATE   (YYYY-MM-DD)" >&2
    exit 2
fi
START="$1"; END="$2"

# Operator runs must not ping the production Healthchecks checks. The jobs
# below read ./.env through Settings.load, and a value set in the environment
# beats the file, so an empty key here means "no pings" for every job this
# script starts. HEALTHCHECKS_PING_URL is emptied too: a legacy URL left in
# .env without a key makes Settings.load refuse to start.
export HEALTHCHECKS_PING_KEY= HEALTHCHECKS_PING_URL=

# Validate the original arguments before any clamping or comparison below:
# date -d accepts relative/noncanonical input ('today', '2026-1-1'), but the
# loop and the range check compare the given strings lexically, so require
# the parsed date to round-trip to the exact YYYY-MM-DD input.
for v in "$START" "$END"; do
    [ "$(date -I -d "$v" 2>/dev/null)" = "$v" ] || {
        echo "[backfill] invalid date: $v (want YYYY-MM-DD)" >&2; exit 2; }
done

PY="${BACKFILL_PY:-venv/bin/python}"
SLEEP_BETWEEN_DAYS="${BACKFILL_SLEEP_S:-2}"
MIN_FREE_GB="${MIN_FREE_GB:-100}"
ORDER="${BACKFILL_ORDER:-newest}"
WORKERS="${BACKFILL_WORKERS:-4}"
case "$WORKERS" in
    ''|*[!0-9]*|0)
        echo "[backfill] BACKFILL_WORKERS must be a positive integer (got '$WORKERS')" >&2
        exit 2
        ;;
esac
# Catches numerically-zero spellings the pattern misses ('00'); xargs -P 0
# would mean *unlimited* parallelism, the opposite of a rejected zero.
if [ "$WORKERS" -lt 1 ]; then
    echo "[backfill] BACKFILL_WORKERS must be a positive integer (got '$WORKERS')" >&2
    exit 2
fi

dotenv_data_root() {
    # DATA_ROOT from .env, read the way Settings.load reads it: the last
    # DATA_ROOT= line, without a trailing CR or surrounding quotes. The
    # parallel mode exports the value to the jobs, and there the environment
    # beats .env, so a quoted value would otherwise become a path with quotes
    # in it.
    local v
    v="$(grep -E '^DATA_ROOT=' .env 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
    v="${v%$'\r'}"
    case "$v" in
        \"*\") v="${v#\"}"; v="${v%\"}" ;;
        \'*\') v="${v#\'}"; v="${v%\'}" ;;
    esac
    printf '%s' "$v"
}
DATA_ROOT="${DATA_ROOT:-$(dotenv_data_root)}"
DATA_ROOT="${DATA_ROOT:-/data/massive}"
MANIFEST="$DATA_ROOT/_meta/flatfile_manifest.json"

# Earliest date each flat-file dataset exists in the bucket. Asking for
# anything earlier just burns requests on 403s.
#   trades_v1 2014, day_aggs_v1 2014, minute_aggs_v1 2022
EARLIEST="2022-01-01"
if [[ "$START" < "$EARLIEST" ]]; then
    echo "[backfill] START $START is before minute_aggs_v1 exists; clamping to $EARLIEST" >&2
    echo "[backfill] (trades_v1/day_aggs_v1 reach back to 2014 -- pull those separately if wanted)" >&2
    START="$EARLIEST"
fi

# Both dates were validated as canonical YYYY-MM-DD above, so a lexical
# comparison is exact. Catch a reversed range here instead of silently
# processing zero dates and reporting "done".
if [[ "$START" > "$END" ]]; then
    echo "[backfill] START $START is after END $END" >&2
    exit 2
fi

# An unreadable/missing DATA_ROOT reads as 0 free, so the loop aborts with
# the clear low-space message instead of dying on an empty string comparison.
free_gb() { df -BG --output=avail "$DATA_ROOT" 2>/dev/null | tail -1 | tr -dc '0-9' || true; }

# The manifest is read ONCE into a rows_kept-aware index, exactly as
# prune_raw.sh builds it: dataset|date, kept only when rows_kept > 0. The old
# check counted entries regardless of rows_kept, so a date whose three files
# parsed to zero SPY/SPX rows was treated as done and skipped forever.
MANIFEST_INDEX="$(mktemp)"
# One line per date whose pull failed. A file, not an array, because in the
# parallel mode each date runs in its own xargs child shell; a short line
# appended with >> is written in one go, so workers cannot mix their lines.
FAILED_LIST="$(mktemp)"
trap 'rm -f "$MANIFEST_INDEX" "$FAILED_LIST"' EXIT
if [ -f "$MANIFEST" ]; then
    python3 - "$MANIFEST" > "$MANIFEST_INDEX" <<'PY'
import json, sys
try:
    rows = json.load(open(sys.argv[1]))
except Exception:
    rows = []
seen = set()
for e in rows:
    if not isinstance(e, dict):
        continue
    if (e.get("rows_kept") or 0) > 0 and e.get("dataset") and e.get("date"):
        seen.add(f"{e['dataset']}|{e['date']}")
print("\n".join(sorted(seen)))
PY
fi

manifest_has_date() {
    # True when the index has all 3 datasets for $1 with rows actually kept.
    [ -s "$MANIFEST_INDEX" ] || return 1
    for ds in trades_v1 minute_aggs_v1 day_aggs_v1; do
        grep -qxF "$ds|$1" "$MANIFEST_INDEX" || return 1
    done
}

# Build the date list in the requested order.
dates=()
d="$START"
while [[ ! "$d" > "$END" ]]; do
    dates+=("$d")
    d="$(date -I -d "$d + 1 day")"
done
if [ "$ORDER" = "newest" ]; then
    mapfile -t dates < <(printf '%s\n' "${dates[@]}" | sort -r)
fi

# Filter out dates already done; the manifest is only appended to during the
# run, so a date skipped here cannot become unfinished mid-run.
todo=()
for d in ${dates[@]+"${dates[@]}"}; do
    manifest_has_date "$d" || todo+=("$d")
done

total=${#dates[@]}
avail="$(free_gb)"; avail="${avail:-0}"
echo "[backfill] $total dates, $ORDER-first, $((total - ${#todo[@]})) already done, ${#todo[@]} to pull, workers $WORKERS, min free ${MIN_FREE_GB}GB, ${avail}GB available"

if [ "${#todo[@]}" -eq 0 ]; then
    echo "[backfill] done ($START .. $END, $ORDER-first)"
    exit 0
fi

run_one() {
    # Pull one date. A per-date failure is logged and recorded in
    # $FAILED_LIST but does not stop the batch; only the low-disk abort
    # propagates (255). The failures are reported, and turn the exit status
    # non-zero, once every date has had its turn.
    local d="$1" rc=0
    avail="$(free_gb)"; avail="${avail:-0}"
    if [ "$avail" -lt "$MIN_FREE_GB" ]; then
        echo "[backfill] ABORT: only ${avail}GB free on $DATA_ROOT (min ${MIN_FREE_GB}GB)" >&2
        echo "[backfill] resume with the same command once space is reclaimed" >&2
        return 255
    fi
    echo "[backfill] $d  [${avail}GB free]"
    "$PY" -m ingest.jobs.flatfile_pull --date "$d" || rc=$?
    if [ "$rc" -ne 0 ]; then
        echo "[backfill] $d flatfile_pull exited $rc — continuing"
        echo "$d" >> "$FAILED_LIST"
    fi
    sleep "$SLEEP_BETWEEN_DAYS"
}

report_failed() {
    # A partial backfill must not look like a complete one: list the dates
    # that failed so they can be retried, and return non-zero if there were any.
    [ -s "$FAILED_LIST" ] || return 0
    echo "[backfill] $(wc -l < "$FAILED_LIST") date(s) FAILED; re-run the same command to retry them:" >&2
    sort "$FAILED_LIST" | sed 's/^/[backfill]   failed: /' >&2
    return 1
}

if [ "$WORKERS" -eq 1 ]; then
    i=0
    for d in ${todo[@]+"${todo[@]}"}; do
        i=$((i + 1))
        echo "[backfill] ($i/${#todo[@]})"
        run_one "$d" || { report_failed || true; exit 1; }
    done
else
    export -f run_one free_gb
    export DATA_ROOT MIN_FREE_GB PY SLEEP_BETWEEN_DAYS FAILED_LIST
    rc=0
    # A worker's 255 (low disk) makes GNU xargs stop launching new dates and
    # exit nonzero; pulls already in flight still finish their current date
    # (bounded work) and free space is re-checked before every launch.
    printf '%s\n' "${todo[@]}" | xargs -r -P "$WORKERS" -n 1 bash -c 'run_one "$1"' _ || rc=$?
    if [ "$rc" -ne 0 ]; then
        echo "[backfill] aborted (worker exit $rc); resume with the same command" >&2
        report_failed || true
        exit 1
    fi
fi
if ! report_failed; then
    echo "[backfill] INCOMPLETE ($START .. $END, $ORDER-first)" >&2
    exit 1
fi
echo "[backfill] done ($START .. $END, $ORDER-first)"
