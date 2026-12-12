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

`backend-ci.yml` and `frontend-ci.yml` are expensive and most PRs touch
only one area, so neither runs on every PR. Requiring their gate names
directly would leave PRs that skip an area waiting forever on a check
that will never post.

`pr-gate.yml` is the shim. It is **not** path-filtered, so it runs on
every PR to `main` and every merge group. Its `detect` job diffs the
change against its base, and its `backend-ci` and `frontend-ci` jobs call
the two area workflows (`uses:`) only when a path on their list changed.
The area workflows have no `pull_request` or `merge_group` trigger of their
own. For each area the required job then either:

* passes vacuously when that area's paths were not touched (the call was
  skipped), or
* passes only when the called workflow's status gate passed and the call
  did not fail and was not cancelled.

PR Gate polls for neither area workflow, so none of its jobs holds a runner
while area CI runs. `PR Gate: Security Workflows` is different: it still
waits for the security and supply-chain workflow runs. Called jobs show in
the PR as `Backend CI / <job>` and `Frontend CI / <job>`. To retry a flaky
area job, use "Re-run failed jobs" on the PR Gate run; "Re-run all jobs"
repeats the whole area CI.

Its `ci-status-gate` job aggregates both area jobs, the workflow contract
guard, and the always-on `PR Gate: Secrets` job (gitleaks and detect-secrets,
including docs-only PRs); a failed scan fails the required `CI Status Gate`.
All four required job contexts must remain available on every PR.
`pr-secrets-non-main.yml` runs the same scans on PRs to other branches.

`BACKEND_PATHS` and `FRONTEND_PATHS` in `pr-gate.yml` must equal the
`push: paths:` blocks of `backend-ci.yml` and `frontend-ci.yml`, and use
only exact paths or `dir/**`. Over-detection only runs an area's CI when it
was not needed; under-detection skips it for a PR that changed it, which is
the dangerous direction. The workflow inventory guard fails the PR when the
lists differ. A change to `pr-gate.yml` itself runs both areas.

A push to `main` that touches backend paths still runs `backend-ci.yml` on
its own, so the unprefixed `Backend CI Status Gate` that `deploy.yml` waits
for and `scripts/railway/deploy_prod.sh` requires still posts on the merged
commit.

A pull request head gets the backend gate's result under two names when its
`PR Gate` run called Backend CI (a backend path changed, or `pr-gate.yml`
itself did): the called job's own `Backend CI / Backend CI Status Gate`, and
the unprefixed `Backend CI Status Gate`. The `backend-status-gate` job in
`pr-gate.yml` posts the second one with the same result, once the called
gate has finished and a runner has picked the job up. It is not a required
context.

The job is named by an expression, and that is deliberate. GitHub works out
a job's name only when the job starts. A job that never starts is listed
under the text of the expression, not under the gate's name. So:

- Area detection found a backend path: the job runs as `Backend CI Status
  Gate` and passes only if the called gate passed.
- Area detection failed or timed out: the job runs under that name and
  fails, so a run that could not tell whether Backend CI was needed leaves a
  failure under the gate's name.
- Area detection found no backend path: the job is skipped and posts nothing
  under the gate's name.
- The run was cancelled, by a newer push or by hand: the job does not start
  and posts nothing under the gate's name. An older `Backend CI Status Gate`
  check on that commit, if there is one, stays the newest under that name.
  This differs from when Backend CI ran on pull requests by itself: a
  cancelled run then left a `cancelled` check under the name. Before
  deploying a commit that is not on `main`, look at its `PR Gate` run as
  well as the gate.

Do not give the job a fixed name: a skipped job still posts a check, and it
would be the newest one. Do not drop `!cancelled()` from its condition: a
job that runs after a cancel keeps the run that replaced it pending until
that job has found a runner and finished.

On a branch other than `main`, `deploy_prod.sh --allow-non-main` accepts the
prefixed `Backend CI / Backend CI Status Gate` job as well as the unprefixed
gate, but only from GitHub Actions, from a `pr-gate.yml` run whose repository
and head repository are both `regengine/RegEngine` (looked up there by name,
not through the checkout's remote), on the checked-out commit. Attempts that
fail that check are ignored before ranking; one GitHub cannot answer for stops
the deploy. Eligible gates are ordered by the validation that produced them,
not by check-run id (an older validation can post its gate after a newer one
already failed): within one run by `run_attempt`, across runs by when the
producing run attempt started (`run_started_at` of the run, or of the
attempt from the attempts API when the gate is from an earlier attempt; each
run and attempt is read once). A success counts only when every eligible
failed or still-running gate is provably older; equal or unknown start times,
or a gate without a GitHub Actions run, leave the order unknown and stop the
deploy. A genuinely later success supersedes an older failure. A
`Backend CI / Backend CI Status Gate` check counts as a success only if its
verified Actions job also completed with `success`. Of several passing gates
that cannot be ordered, one with a known start anchors the comparison with
runs that have posted no gate yet.
Because a re-run keeps the older attempt's check run and its new gate appears
only after its prerequisites finish, the script also compares each GitHub
Actions gate job's `run_attempt` with its own run's latest attempt (attempt
numbers are per run and never compared across runs). Newer attempts are read
newest first from the attempt-scoped jobs API. A re-run lists every job of
the run under the new attempt: a job it did not re-run is a copy with a new
id, a new check run and the new `run_attempt`, and only its `started_at` and
`completed_at` are still those of when it ran. So a job that completed,
was not skipped and finished before the attempt began was carried over, and
every other job is the attempt's own, including one that has not completed;
a skipped job gets fresh times in every attempt, counts as the attempt's own
and is never backend work; a first attempt carries nothing, and a later
attempt whose start cannot be read blocks. A posted gate is traced the same
way: a completed gate job that finished before the attempt it is reported
under began is a copy, and belongs to the first attempt below that began at
or before the job started, so a copy is never newer than the validation it
was copied from. An attempt's own
gate decides it (success settles it). Its own backend jobs without its own
gate block, whatever gates it carried over. Which jobs are backend jobs
depends on the workflow that produced the run, not on the gate's name: in a
`pr-gate.yml` run of `regengine/RegEngine` on this commit they are the
`Backend CI / ` jobs, under either gate name, and in any other run they are
all of its jobs. An attempt with no backend work
is skipped if it carried the gate over (a proven selective re-run), or if a
`pr-gate.yml` attempt positively proves it needed no backend CI: its own
`PR Gate: Area Detection` and `PR Gate: Backend` completed with `success`,
nothing backend was carried over, and the backend call was deliberately not
made. Each of those jobs must name this commit and this attempt; missing
or inconsistent `head_sha`/`run_attempt` is never proof. In the current workflow that is the single `Backend CI` call check
concluding `skipped`; in the older workflow without that call (for example
docs PR #3884, run 48249179620) it is `PR Gate: Backend` running "Detect
backend-relevant changes" and "No backend-relevant changes" with
`success` and skipping "Wait for Backend CI Status Gate". A missing,
failed, cancelled, unfinished or contradicting piece is not proof. A
selective re-run that re-ran none of those jobs defers to the attempt it
carried them from. Otherwise the attempt's backend scope is unknown and it
blocks, whether it is still at change detection or completed after
detection failed or was cancelled. Skipping moves to the earlier attempts,
so neither an unrelated selective re-run nor a docs-only attempt can
resurrect a success from before a failed backend re-run, and a docs-only run
is never deploy evidence on its own. A separate,
newer run that has not posted a gate yet is found by listing trusted
`pr-gate.yml` and `backend-ci.yml` runs of `regengine/RegEngine` with
`head_sha` set to the commit (one bounded page each) and is judged by the
same rules from its first attempt. When that listing reports a higher
`run_attempt` for a run than any attempt already examined (including a run
whose gate was seen), the newly reported attempts are judged the same way,
so an earlier success of that run cannot hide a newer re-run. A later attempt
whose own gate succeeded supersedes the earlier blockers of its run; one that
only carried a gate over or proved it needed no backend CI does not. Such an
own successful gate (exact name and commit, an explicit `run_attempt` equal to
that attempt, no conflicting `run_id`, completed `success`) is also ranked
with the posted gates across runs, even if its check run was not in the first
answer (or was there but pending, failed or unconfirmed, in which case its
verified result replaces the earlier one for that id), but only after it is
correlated with GitHub's records: a fresh
exact-name check-run listing of the gate's own repository (`regengine/RegEngine`
for the reusable gate, the checkout's repository for the standalone one) must
hold exactly that check id, posted by GitHub Actions as a completed success,
and its Actions job there must name the same run, attempt, name and commit
(a run listed upstream must be the same repository and run in the checkout's
repository). A missing check, another app, a skipped or carried gate, or a
missing or mismatched attempt is no evidence. Posted failures do not stop
the deploy before this: they enter the final ranking with the verified
discovered successes, so a newer verified success can clear an older failure
and an older blocker of another run. Each refreshed exact-name listing (at most one per
repository and name, no further refresh) is then reconciled with what was
seen before the final ranking: a gate whose state changed is updated (to
success only when its Actions job, same run and attempt, confirms it); a new
gate is admitted under the initial provenance rules (trusted `pr-gate.yml`
run and GitHub Actions for the reusable gate) with its newer attempts walked,
so a newer failed or pending validation that surfaced in the same listing
still refuses; a gate missing from the listing, or a listing that could not
be read, keeps its earlier evidence; and a discovered success that failed its
cross-check never re-enters. When a gate becomes verified passing evidence in
this pass or the discovery check, a blocker recorded while that same run
attempt was still pending (its only own gate job was that gate, or none had
posted yet) is retired; blockers of other runs or newer attempts, completed
failures and ambiguous attempts stay. A
blocking attempt stops the deploy unless the run attempt that produced the
chosen gate started after it did (a genuinely newer validation; the same
start time that orders posted gates). A blocking attempt is timed by its own
`run_started_at` (from the attempts API for an earlier attempt), never by a
job's start; when that is unavailable it always blocks.
The gate job's own start time is not used,
because the gate starts only after its validation finished; when the
producing attempt's start is unknown, every blocker counts. The aggregate `PR Gate: Backend` never
counts, because it passes when no backend test was needed. On `main`, and
whenever `CI_GATE_NAME` is set, only that one gate name is queried and counts, so the
production path still requires the standalone `Backend CI Status Gate`.
Results of that name that agree, or a sole result (including one from another
CI provider), decide alone. When they disagree, each GitHub Actions result is
traced to its producing run and attempt in the checkout's repository (at most
20) and ordered the same way, never by check-run id, completion time or the
gate job's start; a success counts only if every failed or pending result is
provably older, and equal, unknown or untraceable order refuses. A
manual `gh workflow run backend-ci.yml --ref <branch>` still posts the
unprefixed gate and satisfies the non-main check too.

When one `PR Gate` run posts both names and both passed, the script accepts
the commit and reports the unprefixed gate. A run that needed no Backend CI
lists the skipped `backend-status-gate` job under its expression text, and
the script still counts that run as one that needed no backend CI.

Do not set `CI_GATE_NAME` to `PR Gate: Backend`: it also passes when no
backend path changed and Backend CI did not run.

## Merge queue

After these workflow changes land, configure the queue as a repository ruleset
on `main`: squash merging, `ALLGREEN`, and a check timeout of 180 minutes.
Required-context workflows need `merge_group: types: [checks_requested]`
triggers. Without them the queue would deadlock waiting for checks on the
merge-group SHA. `backend-ci.yml` and `frontend-ci.yml` need none: PR Gate
calls them inside its own merge-group run. The workflow inventory guard
enforces the first rule, and fails an area workflow that has a
`pull_request` or `merge_group` trigger of its own.

With the queue on, `PR Gate` also runs for each merge group. When that run
calls Backend CI, its `backend-status-gate` job posts `Backend CI Status
Gate` on the merge group's commit, as `backend-ci.yml` did while it had a
`merge_group` trigger of its own. If that commit is the one that lands on
`main`, `deploy.yml`, which waits for that name, can find the merge group's
result there before the push run of `backend-ci.yml` has posted its own.
Decide whether that is wanted before turning the queue on.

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
