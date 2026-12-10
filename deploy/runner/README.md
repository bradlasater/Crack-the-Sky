# Self-hosted runner: job-started hook

The `box` workflow runs on a self-hosted GitHub Actions runner on the ingest
box. That runner can read the market-data credentials and `/data/massive`.
The repo is public, so we must make sure that only our own jobs run there.

`job-started.sh` is a hook. The runner runs it before every job. If the hook
exits with a non-zero code, the job fails before any of its steps run.

The hook allows a job only when both are true:

- `GITHUB_EVENT_NAME` is `push`, `schedule` or `workflow_dispatch`;
- `GITHUB_REPOSITORY` is `bradlasater/Crack-the-Sky` (set at the top of the
  script).

It refuses everything else, for example `pull_request` and
`pull_request_target`. A pull request from a fork uses the fork's own
workflow files, so it could add a job for this runner. The event check stops
that job.

## Install (once, on the box)

1. Copy the hook out of the repo, to a place that jobs do not overwrite.
   Do not point the runner at a file under `_work/`: every checkout replaces
   that folder.

   ```sh
   mkdir -p ~/actions-runner/hooks
   install -m 755 ~/crack-the-sky/deploy/runner/job-started.sh ~/actions-runner/hooks/
   ```

2. Tell the runner to use it. Add this line to `~/actions-runner/.env` (the
   runner's own `.env`, not the repo's), with the full path:

   ```sh
   ACTIONS_RUNNER_HOOK_JOB_STARTED=/home/<user>/actions-runner/hooks/job-started.sh
   ```

   You can also set it with `Environment=` in the runner's systemd service.

3. Restart the runner, so that it reads the new setting:

   ```sh
   systemctl --user restart actions-runner.service
   ```

4. Check it. Start the `box` workflow by hand (Actions -> box -> Run
   workflow). Near the start of the job log, the hook's step shows
   `job-started hook: allowed event 'workflow_dispatch'`.

When you change `job-started.sh` in the repo, repeat step 1. If the repo is
renamed, change `EXPECTED_REPOSITORY` first, or the hook refuses every job.

## Also needed: a GitHub setting

The hook is the second line of defence. The first one is a repo setting that
only the owner can change, and the hook does not replace it:

Settings -> Actions -> General -> "Fork pull request workflows from outside
collaborators" -> **"Require approval for all outside collaborators"**.

With this setting, a fork pull request does not start any workflow until the
owner approves it.
