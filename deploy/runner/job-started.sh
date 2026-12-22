#!/usr/bin/env bash
# Job-started hook for the self-hosted GitHub Actions runner on the ingest box.
#
# The runner runs the script named in ACTIONS_RUNNER_HOOK_JOB_STARTED before
# every job, and a non-zero exit fails the job before any of its steps run.
# This runner sits next to live (read-only) market-data credentials, and the
# repo is public. A pull request from a fork runs the workflow files from the
# fork, so the fork can add a job for [self-hosted, linux] even though box.yml
# has no pull_request trigger. GITHUB_REPOSITORY is still this repo in that
# case, so the event name is the check that stops it.
#
# Allowed: push and workflow_dispatch (both need write access to the repo)
# and schedule (runs the default branch). Everything else is refused, and so
# is a job from any other repository. A missing value is refused too: when in
# doubt, the job does not run.
#
# See deploy/runner/README.md for how to install it.
set -euo pipefail

EXPECTED_REPOSITORY="bradlasater/Crack-the-Sky"
ALLOWED_EVENTS=(push schedule workflow_dispatch)

event="${GITHUB_EVENT_NAME:-}"
repo="${GITHUB_REPOSITORY:-}"

refuse() {
    echo "job-started hook: refusing this job on the self-hosted runner: $1" >&2
    echo "job-started hook: allowed events are ${ALLOWED_EVENTS[*]}, in $EXPECTED_REPOSITORY only" >&2
    exit 1
}

if [ "$repo" != "$EXPECTED_REPOSITORY" ]; then
    refuse "repository is '${repo:-<unset>}', expected '$EXPECTED_REPOSITORY'"
fi

for allowed in "${ALLOWED_EVENTS[@]}"; do
    if [ "$event" = "$allowed" ]; then
        echo "job-started hook: allowed event '$event' in $repo"
        exit 0
    fi
done

refuse "event '${event:-<unset>}' is not allowed"
