# Only our own code may run on the box

- **Status:** accepted
- **Date:** 2026-09-22; hook and approval setting 2026-12-10
- **Code:** `.github/workflows/box.yml`, `deploy/runner/`

## Decision

The repo is public, and it stays public. The self-hosted runner can read the
market-data keys, the broker report token and `/data/massive`. Four layers keep
other people's code away from it:

1. `box.yml` has no `pull_request` trigger. A push to any branch already runs it,
   and the pull request shows the result.
2. The job has an `if:` rule: same repo only, and no Dependabot pushes.
3. The runner's own hook, `deploy/runner/job-started.sh`, refuses every event
   except `push`, `schedule` and `workflow_dispatch`, and every other repository.
4. The GitHub setting "Require approval for all outside collaborators" is on.

## Why

**A push is safe,** because it needs write access, and the account has two-factor
login. A pull request is not: anyone can open one from a fork.

**Removing the trigger is not enough.** A pull request runs the workflow files of
the fork. The fork can add its own job for this runner. Only layers 3 and 4 stop
that. Layer 4 is a setting, so no file here can check it.

**The `if:` rule does nothing today.** It is there for the day when someone adds
the trigger again.

**Dependabot pushes to this repo.** Without the rule, a new version of a package
would run next to the keys before a person has read it. `ci.yml` tests those
branches on GitHub's machines. The rule applies only to pushes, because GitHub
can name a bot as the actor of a scheduled run, and that run must not be skipped.

**What an attacker could reach:** the keys only read data and cannot move money.
The risk is that data or keys leak.

**Pinned actions.** A tag can be moved to other code, so actions use the full
commit SHA. `ansible-core` is pinned too, but its own dependencies are not.

## What would change it

A runner on a machine without keys.
