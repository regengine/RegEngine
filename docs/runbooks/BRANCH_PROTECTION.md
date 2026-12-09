# Branch protection — required contexts and the rules around them

Updated: 2026-10-20 from the four required contexts supplied for `main`.
Live branch-protection settings were not independently queried in this update.
The table matches `scripts/workflow_inventory.txt`; see the historical
`enforce_admins` caveat under "No admin-override merges".

## Required contexts

`main` requires these four status-check contexts:

| Required context | Emitted by | Workflow file |
| --- | --- | --- |
| `CI Status Gate` | job `ci-status-gate` | `.github/workflows/pr-gate.yml` |
| `PR Gate: Backend` | job `backend` | `.github/workflows/pr-gate.yml` |
| `PR Gate: Frontend` | job `frontend` | `.github/workflows/pr-gate.yml` |
| `PR Gate: Workflow Contract` | job `workflow-contract` | `.github/workflows/pr-gate.yml` |

A context is a **bare string**. GitHub does not know which workflow is
supposed to emit it and will not warn you when nothing does — it just
shows "Expected — waiting for status to be reported" forever.

`scripts/check_workflow_inventory.py` is the guard that closes that gap.
It reads `scripts/workflow_inventory.txt` (the checked-in mirror of these
settings) and fails CI if a required context is unemitted or unreachable,
or if the workflow file set drifts. It runs as `PR Gate: Workflow
Contract`, which feeds the `CI Status Gate` aggregate — so breaking the
contract fails the one required check.

## What the shim is for

`backend-ci.yml` and `frontend-ci.yml` each run for a pull request only
when its own paths changed. A frontend-only PR never produces `Backend CI
Status Gate`, and a backend-only PR never produces `Frontend CI Status
Gate`, so requiring those job names directly would leave cross-area PRs
waiting forever on a check that will never post.

`pr-gate.yml` is the shim. It is **not** path-filtered, so it runs on
every PR to `main`, and for each area it either:

* passes vacuously when that area's paths were not touched (the real
  workflow legitimately did not run), or
* takes the result of that area's real gate when the paths were touched.

The two areas get that result in different ways.

Backend is polled. `backend-ci.yml` is path-filtered on `pull_request`, and
`PR Gate: Backend` waits for `Backend CI Status Gate` on the head SHA and
mirrors it.

Frontend is called. `frontend-ci.yml` has no `pull_request` or
`merge_group` trigger: PR Gate's `detect` job diffs the change, its
`frontend-ci` job calls `frontend-ci.yml` (`uses:`) only when a
`FRONTEND_PATHS` path changed, and `PR Gate: Frontend` passes only when the
called workflow's status gate passed. Frontend jobs show in the PR as
`Frontend CI / <job>`. To retry a flaky frontend job, use "Re-run failed
jobs" on the PR Gate run.

Its `ci-status-gate` job aggregates both area jobs, the workflow contract
guard, and the always-on `PR Gate: Secrets` job (gitleaks and detect-secrets,
including docs-only PRs); a failed scan fails the required `CI Status Gate`.
All four required job contexts must remain available on every PR.
`pr-secrets-non-main.yml` runs the same scans on PRs to other branches.

The backend `PATHS` list inside `pr-gate.yml` must mirror the
`pull_request: paths:` block in `backend-ci.yml`. Drift is biased safe:
over-detection makes the shim wait for a real gate that never appears and
time out (spurious block, recoverable), while the dangerous direction —
passing an area whose real gate actually failed — only happens on
under-detection.

`FRONTEND_PATHS` in `pr-gate.yml` must equal the `push: paths:` block of
`frontend-ci.yml`, and use only exact paths or `dir/**`. Over-detection
only runs Frontend CI when it was not needed; under-detection skips it for
a PR that changed its paths, which is the dangerous direction, so the
workflow inventory guard fails the PR when the lists differ. A change to
`pr-gate.yml` itself runs Frontend CI.

## Merge queue

After these workflow changes land, configure the queue as a repository ruleset
on `main`: squash merging, `ALLGREEN`, and a check timeout of 180 minutes.
Required-context workflows need `merge_group: types: [checks_requested]`
triggers, as does `backend-ci.yml` because PR Gate mirrors its gate. Without
these triggers the queue would deadlock waiting for checks on the merge-group
SHA. `frontend-ci.yml` needs none: PR Gate calls it inside its own
merge-group run. The workflow inventory guard enforces both rules.

`gh pr merge --squash --auto` enqueues the PR. To turn the queue off,
disable or delete its repository ruleset; removing workflow triggers while
the queue is enabled would leave required checks pending forever.

## Rules

### No admin-override merges

If a required check cannot pass, fix the check or fix branch protection —
do not merge past it.

> **Historical caveat (verified 2026-08-01): this rule was policy, not a
> setting.** At that time, live protection had `"enforce_admins": {"enabled": false}`
> (from `gh api repos/regengine/RegEngine/branches/main/protection`:
> `{"strict": true, "contexts": [the then-required 8], "enforce_admins": false,
> "required_approving_review_count": 1, "allow_force_pushes": false,
> "allow_deletions": false}`). An admin could merge past a red required
> check. Turning `enforce_admins` on in the settings UI would
> make the rule mechanical — that is an operator decision, deliberately
> not changed by the verification pass that recorded this.
>
> **Decision (2026-08-01): stays OFF for now.** The protection also
> required 1 approving review, and PR authors cannot approve their own
> PRs — with a single maintainer, every merge necessarily uses the admin
> path to satisfy the review requirement (with green checks). Enabling
> `enforce_admins` then would therefore have hard-blocked ALL merges, not just
> overrides of red checks. Revisit when a second reviewer exists, or if
> the review requirement is dropped to 0 (then `enforce_admins` can be
> enabled and the no-override rule becomes fully mechanical).

Two incidents came from overrides:

* **The phantom context.** From #2551 until 2026-07-31, `CI Status Gate`
  was required but emitted by *nothing* (the real jobs are named `Backend
  CI Status Gate` and `Frontend CI Status Gate`). Every PR in that window
  was merged via admin override, which also silenced every other required
  check on those merges.
* **The unreachable context.** `security.yml` previously carried
  `paths-ignore: ['**/*.md', 'docs/**', ...]` on `pull_request`, so a
  docs-only PR never produced six of the eight required contexts and was
  structurally unmergeable without an override. That filter can now be
  restored because those six contexts are no longer required.

Both classes fail the contract guard when they affect a currently required
context.

### One migration-bearing PR on `main` at a time

Alembic's revision DAG must have exactly one head. Three head-forks
landed inside 48 hours (v099/v100, v101/v102, and the v101/v102 → v103
reparent) because two migration-bearing PRs were open simultaneously:
each was single-headed against the `main` it branched from, and the fork
only existed after both merged.

Strict mode helps — the second PR must update to the merged `main`
before merging, at which point `scripts/check_alembic_revisions.py` sees
both heads and fails. Do not bypass that failure by merging the fork and
"fixing it after"; rebase the second migration onto the new head, or use
`alembic merge -m 'merge heads' <head1> <head2>`.

Coverage: the MULTIPLE HEADS check in
`scripts/check_alembic_revisions.py` (runs as the `Alembic revision ID
guard` job in `backend-ci.yml`), with proof fixtures in
`tests/scripts/test_check_alembic_revisions.py::TestMultipleHeadsGuard`
— including a test that runs the guard against the live
`alembic/versions/` tree, so a merged fork fails the test suite as well
as the CI script.

### Changing branch protection

Branch protection lives in the GitHub settings UI; it cannot be changed
from the repository. When you change it:

1. Update `[required-contexts]` in `scripts/workflow_inventory.txt` in
   the same PR.
2. Update the table at the top of this runbook.
3. Confirm every new required context is emitted by a job in a workflow
   that runs on **every** pull request — a `pull_request:` trigger with
   no `paths:` / `paths-ignore:` filter. The guard enforces this, but
   knowing the rule saves a round-trip.

Renaming a job that emits a required context, deleting its workflow, or
adding a path filter to it all break merging for every PR until branch
protection is edited to match. The guard fails the PR that would cause
it, which is the point.

### Verifying the live settings

```bash
gh api repos/regengine/RegEngine/branches/main/protection --jq '.required_status_checks.contexts'
```

Compare against `[required-contexts]` in `scripts/workflow_inventory.txt`.
The guard cannot read GitHub settings from CI (it would need a token with
admin scope), so the inventory is a hand-maintained mirror — this command
is how you check the mirror is still honest.
