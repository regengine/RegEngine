#!/usr/bin/env bash
# Hand-run production deploy that stamps the commit the same way
# .github/workflows/deploy.yml does.
#
# Why this exists: the image has no .git (.dockerignore excludes it), so the
# only way /health can report which commit is serving is the build-sha.txt
# the Dockerfile copies to /app/build-sha.txt. The tracked file is the
# placeholder "unknown" so a plain checkout never carries a stale SHA. The
# workflow overwrites it with github.sha before `railway up`; a bare
# `railway up` from a laptop ships the placeholder and /health answers
# commit_sha: null (that is what the 2026-10-29 deploy did). This script
# closes that gap for manual deploys:
#
#   1. refuse to run with a dirty working tree
#   2. write `git rev-parse HEAD` into build-sha.txt
#   3. `railway up --ci` against the production project, environment and
#      service, named explicitly so a stray `railway link` cannot redirect it
#   4. restore the placeholder (also on failure, via trap)
#   5. poll /health until build.commit_sha equals the stamped SHA
#
# Usage:
#   scripts/railway/deploy_prod.sh                  # real deploy
#   scripts/railway/deploy_prod.sh --dry-run        # everything except railway up
#                                                   # and the health poll
#   scripts/railway/deploy_prod.sh --allow-non-main # ship a commit that is not
#                                                   # on main (otherwise refused)
#   scripts/railway/deploy_prod.sh --skip-ci-gate   # do not require a passing
#                                                   # "Backend CI Status Gate"
#
# CI gate: the newest "Backend CI Status Gate" check run on the checked-out
# commit must be completed with conclusion success; when its results disagree,
# "newest" means the latest producing validation (run attempt), never the
# highest check-run id, and an unprovable order refuses. With --allow-non-main on a
# branch other than main, the reusable backend job PR Gate runs on a pull
# request head ("Backend CI / Backend CI Status Gate") is accepted as well,
# but only from GitHub Actions, from a pr-gate.yml run of this repository on
# this exact commit. The aggregate "PR Gate: Backend" never counts: it passes
# when no backend test ran. There, gates of different runs are ordered by when
# the validation (run attempt) that produced them started, and a PR Gate run
# that proves it needed no backend CI neither blocks nor counts.
#
# Environment (all optional; the defaults are production):
#   BACKEND_URL           health base URL   (default https://api.regengine.co,
#                         the custom domain; deploy.yml polls the raw Railway
#                         hostname, which fronts the same deployment)
#   RAILWAY_PROJECT       `railway up --project`      (default RegEngine-Prod id)
#   RAILWAY_SERVICE       `railway up --service`      (default RegEngine)
#   RAILWAY_ENVIRONMENT   `railway up --environment`  (default production)
#   DEPLOY_TIMEOUT_SECS   health poll budget (default 900, mirrors deploy.yml)
#   CI_GATE_NAME          check run that must be success (default
#                         "Backend CI Status Gate", as deploy.yml waits for).
#                         When set, exactly this name is required and the
#                         non-main PR Gate fallback is not used.
set -euo pipefail

PLACEHOLDER="unknown"
STAMP_FILE="build-sha.txt"
BACKEND_URL="${BACKEND_URL:-https://api.regengine.co}"
# deploy.yml passes Railway ids from secrets; the CLI also resolves service
# and environment by name within the project (the 2026-10-29 hand deploy used
# exactly these names). The RAILWAY_*_ID variables deploy.yml reads are not
# consulted here: set RAILWAY_PROJECT / RAILWAY_SERVICE / RAILWAY_ENVIRONMENT.
RAILWAY_PROJECT="${RAILWAY_PROJECT:-4e1d16d9-0d88-4b88-8eb9-5c0ae38e2b51}"
RAILWAY_SERVICE="${RAILWAY_SERVICE:-RegEngine}"
RAILWAY_ENVIRONMENT="${RAILWAY_ENVIRONMENT:-production}"
DEPLOY_TIMEOUT_SECS="${DEPLOY_TIMEOUT_SECS:-900}"
STANDALONE_GATE_NAME="Backend CI Status Gate"
# What the check-runs API names backend-ci.yml's gate job when pr-gate.yml
# calls it as its "Backend CI" job (the only place a PR head gets it).
PR_GATE_BACKEND_GATE_NAME="Backend CI / Backend CI Status Gate"
PR_GATE_WORKFLOW_PATH=".github/workflows/pr-gate.yml"
# pr-gate.yml's own jobs that decide and record whether an attempt needed
# backend CI at all: area detection, the "Backend CI" call (a single skipped
# check under this exact name when it is not called) and the aggregate.
PR_GATE_DETECT_JOB="PR Gate: Area Detection"
PR_GATE_BACKEND_CALL_JOB="Backend CI"
PR_GATE_BACKEND_AGGREGATE="PR Gate: Backend"
# The fallback is looked up in, and its run must belong to, this repository
# by name, never the one the checkout's remote resolves to (a fork's own PR
# Gate run would otherwise vouch for itself).
UPSTREAM_REPO="regengine/RegEngine"
GITHUB_ACTIONS_APP_SLUG="github-actions"
GITHUB_ACTIONS_APP_ID=15368
# Bound on the re-run attempts of one Actions run the CI gate looks through.
MAX_ATTEMPT_LOOKUPS=10
# Bound on the runs per workflow and commit the CI gate discovers (one page).
MAX_DISCOVERED_RUNS=20
# Bound on the GitHub Actions results of the one selected gate name traced to
# their run attempts on main or with CI_GATE_NAME (only when they disagree).
MAX_RANKED_GATES=20
# A workflow run this deploy may rely on: that workflow, this exact commit,
# run in and for $UPSTREAM_REPO (never a fork vouching for itself).
TRUSTED_RUN_JQ='def trusted_run($path; $sha; $repo):
    ((.path // "") | sub("@.*$"; "")) == $path
    and .head_sha == $sha
    and ((.repository.full_name // "") | ascii_downcase) == ($repo | ascii_downcase)
    and ((.head_repository.full_name // "") | ascii_downcase) == ($repo | ascii_downcase);'
# One identity for a run however it was looked up: its repository as the run
# itself reports it (case-insensitive) and its id. API routes keep their own
# namespace ("{owner}/{repo}" or $UPSTREAM_REPO); a run that does not name its
# repository keeps the route's, so it never matches a run of another (or
# unknown) repository, and a fork's run never matches an upstream one.
RUN_KEY_JQ='def run_key($route): ((.repository.full_name // "") | ascii_downcase) as $r
    | (if $r != "" then $r else "route:" + $route end) + "|" + (.id | tostring);'
CI_GATE_NAME_EXPLICIT=0
if [ -n "${CI_GATE_NAME:-}" ]; then
    CI_GATE_NAME_EXPLICIT=1
fi
CI_GATE_NAME="${CI_GATE_NAME:-$STANDALONE_GATE_NAME}"
DRY_RUN=0
ALLOW_NON_MAIN=0
SKIP_CI_GATE=0

for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        --allow-non-main) ALLOW_NON_MAIN=1 ;;
        --skip-ci-gate) SKIP_CI_GATE=1 ;;
        -h|--help)
            sed -n '2,53p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "error: unknown argument: $arg (try --help)" >&2
            exit 2
            ;;
    esac
done

die() {
    echo "error: $*" >&2
    exit 1
}

command -v git >/dev/null 2>&1 || die "git is required but not found in PATH"

# Everything below runs from the repository root: the Dockerfile and the
# stamp file live there, and `railway up` uploads the current directory.
repo_root="$(git rev-parse --show-toplevel 2>/dev/null)" || die "not inside a git checkout"
cd "$repo_root"

# `railway up` indexes the upload relative to the git toplevel and fails with
# "Indexing... prefix not found" when `.git` is a worktree pointer file instead
# of a directory (observed 2026-10-29). Refuse here rather than after stamping.
if [ ! -d "$repo_root/.git" ]; then
    die "$repo_root is a git worktree (.git is a file). \`railway up\` cannot index a worktree; run this from the primary checkout."
fi

# --- Preconditions. Nothing is touched until all of these pass. -------------

dirty="$(git status --porcelain --untracked-files=all)"
if [ -n "$dirty" ]; then
    echo "error: working tree is not clean. A deploy must ship exactly one" >&2
    echo "commit, and \`railway up\` uploads whatever is on disk, tracked or not." >&2
    echo "Commit, discard, or move these first:" >&2
    printf '%s\n' "$dirty" >&2
    exit 1
fi

[ -f "$STAMP_FILE" ] || die "$STAMP_FILE is missing from the checkout"
if [ "$(cat "$STAMP_FILE")" != "$PLACEHOLDER" ]; then
    die "$STAMP_FILE is tracked as '$(cat "$STAMP_FILE")', expected the placeholder '$PLACEHOLDER'. Fix the tracked file before deploying."
fi

if [ "$DRY_RUN" -eq 0 ]; then
    for tool in railway curl jq; do
        command -v "$tool" >/dev/null 2>&1 || die "$tool is required but not found in PATH"
    done
fi
if [ "$SKIP_CI_GATE" -eq 0 ]; then
    for tool in gh jq; do
        command -v "$tool" >/dev/null 2>&1 || die "$tool is required for the CI gate check (or pass --skip-ci-gate)"
    done
fi

sha="$(git rev-parse HEAD)"
branch="$(git rev-parse --abbrev-ref HEAD)"

echo "checkout:  $repo_root"
echo "branch:    $branch"
echo "commit:    $sha"
echo "target:    project=$RAILWAY_PROJECT service=$RAILWAY_SERVICE environment=$RAILWAY_ENVIRONMENT"
if [ "$branch" != "main" ] && [ "$ALLOW_NON_MAIN" -eq 0 ]; then
    die "HEAD is on '$branch', not main. Production ships main; pass --allow-non-main to ship this commit knowingly."
fi

# --- CI gate (mirrors deploy.yml's wait-for-ci step). ------------------------
#
# deploy.yml refused to upload a commit whose "Backend CI Status Gate" was not
# success (skipped does not count). A hand deploy must not be looser.
#
# main (with or without --allow-non-main) and an explicit CI_GATE_NAME accept
# only that one name. A pull request head never gets the standalone gate:
# PR Gate calls backend-ci.yml, whose gate job then reports as
# "Backend CI / Backend CI Status Gate". An explicitly allowed non-main
# checkout may therefore use that job too, but only a genuine one: posted by
# GitHub Actions, for this commit, by a pr-gate.yml run of $UPSTREAM_REPO
# whose head repository is also $UPSTREAM_REPO. Each fallback attempt's
# provenance is checked before ranking: an attempt that fails it is ignored,
# and one that cannot be checked (API error) stops the deploy.
#
# Every eligible attempt of every accepted name counts (filter=all). Gates are
# GitHub Actions jobs of possibly overlapping validations, and a gate job's id
# (or completion time) only says when that validation finished and posted it.
# So they are never ranked by id. On main and with an explicit CI_GATE_NAME
# only that one name is queried; results that agree (or a sole result, e.g.
# from another CI provider) decide alone, and when they disagree each one
# GitHub Actions posted is traced through the checkout repository's jobs and
# runs API (bounded by MAX_RANKED_GATES) and ranked as below; a result with
# no traceable Actions run cannot be ordered, so mixed outcomes then refuse.
# Everywhere they are ordered by the validation
# that produced them: within one run by producing attempt (never by id; one
# attempt does not order its own gates), across runs by
# when the producing run attempt started (the run's run_started_at for its
# latest attempt, the attempts API for an earlier one; each run and attempt
# is read once). The producing attempt is not always the run_attempt the jobs
# API reports: a re-run lists every job of the run under the new attempt, and
# a job it did not re-run is a copy with a new id, a new check run and the new
# run_attempt, keeping only its started_at and completed_at (read from
# regengine/RegEngine re-runs on 2026-12-12). So a completed gate job that
# finished before its reported attempt began is such a copy, and is traced
# down to the first attempt that began at or before the job started
# (producing_attempt); a copy is never newer than the validation it was
# copied from, and one that cannot be traced stops the deploy. A success counts only if every posted gate that failed or is
# pending is provably older; an equal or unknown start (or a gate with no
# Actions run) leaves the order unknown and refuses. A genuinely later
# success therefore supersedes an older failure, and an older validation that
# posts its success late cannot mask a newer failed or pending one. The gate
# job's own start never orders validations: for queued or cancelled jobs it
# can be null, and it only starts once its validation is done. It only says
# which attempt of its run the job ran in.
#
# Re-runs: GitHub keeps an older attempt's check run after the run is
# re-run, and a re-run's gate job (which needs every other backend job) only
# appears once its prerequisites finish. So, on an explicitly allowed
# non-main checkout (CI_GATE_NAME unset), each eligible GitHub Actions gate job
# is compared with its run's latest run_attempt. When the run has a newer
# attempt, the attempts after the job's (attempt numbers are per run, never
# compared across runs) are read newest first from the attempt-scoped jobs
# API, telling the jobs each attempt ran from the copies of jobs it carried
# over by their times: a job that completed, was not skipped and finished
# before the attempt began was carried over; every other job is the
# attempt's own, including one that has not completed, whatever start it
# reports (a skipped job gets fresh times in every attempt, so it is always
# the attempt's own and never counts as backend work; a first attempt
# carries nothing; a later attempt whose start cannot be read blocks). An
# attempt's own gate decides it (success settles it); own
# backend jobs without an own gate block, whatever gates were carried over; an
# attempt with no backend work is skipped only if it carried the gate over (a
# proven selective re-run), or, for pr-gate.yml, if it positively proves it
# needed no backend CI: its own "PR Gate: Area Detection" and "PR Gate:
# Backend" completed with success, nothing backend was carried over, and the
# backend call was deliberately not made (the "Backend CI" call posted only
# skipped; or, in the older pr-gate.yml without that call, "PR Gate: Backend"
# ran "Detect backend-relevant changes" and "No backend-relevant changes" and
# skipped "Wait for Backend CI Status Gate"), with no step saying otherwise.
# A selective re-run that re-ran none of those jobs but carried them over
# defers to the attempt they came from. Otherwise its backend scope is
# unknown: still at change detection, or completed after detection failed or
# was cancelled, it blocks. Skipping moves on to the earlier attempts, so
# neither an unrelated selective re-run nor a docs-only attempt can hide an
# earlier failed backend re-run, and a run that only proves it needed no
# backend CI is never evidence by itself.
#
# A separate, newer run on the same commit may not have posted any gate yet,
# so trusted upstream pr-gate.yml and backend-ci.yml runs are also listed by
# workflow with head_sha=<commit> (one bounded page each). For each listed
# run whose latest attempt did not start before the run attempt behind the
# chosen gate, the attempts after the highest one already examined for that
# run (none for a run no seen gate job belongs to) are walked by the same
# rules, so a re-run reported only by the listing is not masked by an earlier
# success of its run.
#
# A blocking attempt stops the deploy, unless the run attempt that produced
# the chosen gate demonstrably started after it (a genuinely newer
# validation, e.g. of the other gate): the same producing-attempt start that
# orders posted gates, here the blocking attempt's own run_started_at (never
# a job's start). Unknown order waits. A later attempt of the same run whose
# own gate succeeded supersedes that run's earlier blockers; one that only
# carried a gate over or proved it needed no backend CI does not.
#
# Such an own successful gate (exact name and commit, explicit run_attempt of
# that attempt, no conflicting run_id, completed success) is also passing
# evidence across runs, whether or not its check run was in the first answer
# (one that was, but pending, failed or unconfirmed, is refreshed the same
# way and its verified result replaces the earlier one).
# It is ranked with the posted gates only once correlated with GitHub's own
# records: the run is trusted, a fresh exact-name check-run listing of the
# gate's repository (upstream for the reusable gate, the checkout's for the
# standalone one) holds exactly that check id, posted by GitHub Actions as a
# completed success, and its Actions job there names the same run, attempt,
# name and commit (a run listed upstream must be the same repository and run
# in the checkout's repository). Otherwise it is no evidence. Posted failures
# are not refused before this: the posted gates only bound which listed runs
# are walked, and the final ranking (posted plus verified gates) chooses the
# gate whose producing attempt start anchors the blockers. A later verified
# success thus supersedes an older blocker of another run; a blocker that
# started at the same time, at an unknown time, or later still refuses.
# Before that final ranking the refreshed listings are reconciled once with
# the earlier evidence (reconcile_refreshed): changed gates are updated, new
# eligible gates in them are ranked (and their runs walked), and gates missing
# from them keep what was seen before. Whenever a gate becomes verified
# passing evidence this way, a blocker recorded while that same run attempt
# was still pending (its sole own gate job was that gate, or none had posted)
# is retired (retire_settled_blocker); blockers of other runs or attempts and
# completed failures stay.

if [ "$SKIP_CI_GATE" -eq 0 ]; then
    gate_names=("$CI_GATE_NAME")
    if [ "$CI_GATE_NAME_EXPLICIT" -eq 0 ] && [ "$branch" != "main" ] && [ "$ALLOW_NON_MAIN" -eq 1 ]; then
        gate_names+=("$PR_GATE_BACKEND_GATE_NAME")
    fi
    nonmain_attempts=0
    if [ "$CI_GATE_NAME_EXPLICIT" -eq 0 ] && [ "$branch" != "main" ] && [ "$ALLOW_NON_MAIN" -eq 1 ]; then
        nonmain_attempts=1
    fi
    gate_label="$(printf '"%s" or ' "${gate_names[@]}")"
    gate_label="${gate_label% or }"

    # walk_scope GATE RUN_JSON: sets walk_related and walk_scoped, the
    # RELATED_PREFIX and SCOPED that check_newer_attempt gets for a gate job
    # of that run. Which jobs of a run are backend work depends on the
    # workflow that produced the run, not on the gate's name: pr-gate.yml
    # posts both gate names, and in its runs only the "Backend CI / " jobs
    # are backend work, while every job of a backend-ci.yml run is. The
    # reusable gate is only ever kept from a trusted pr-gate.yml run. Under
    # the unprefixed name the run must itself be one (workflow path, commit,
    # $UPSTREAM_REPO as repository and head repository); any other run, or
    # one that cannot be read, keeps every job as backend work.
    walk_scope() {
        walk_related=""
        walk_scoped=0
        if [ "$1" = "$PR_GATE_BACKEND_GATE_NAME" ] || [ "$(jq -r --arg path "$PR_GATE_WORKFLOW_PATH" \
            --arg sha "$sha" --arg repo "$UPSTREAM_REPO" "$TRUSTED_RUN_JQ"' trusted_run($path; $sha; $repo)' \
            <<<"$2" 2>/dev/null)" = "true" ]; then
            walk_related="Backend CI / "
            walk_scoped=1
        fi
    }

    # check_newer_attempt REPO JOB_ID JOB_ATTEMPT RUN_ID RUN_JSON GATE RELATED_PREFIX [SCOPED]
    # (JOB_ID 0 / JOB_ATTEMPT 0: a discovered run none of whose gates was seen.
    # SCOPED=1: a pr-gate.yml run, whose attempts can prove they needed no
    # backend CI; see no_backend_scope below.)
    # Attempt numbers are local to RUN_ID and are only compared within it.
    # Walks RUN_ID's attempts after JOB_ATTEMPT, newest first, using each
    # job's completion against the attempt's start to tell jobs the attempt
    # ran from the copies of ones it carried over.
    # A current GATE job decides (success settles it, anything else blocks);
    # current backend jobs (RELATED_PREFIX; "" = every job) without a current
    # gate block; an attempt with no backend work is skipped only if it
    # carried the gate over, or (SCOPED) positively proves that it needed no
    # backend CI. Skipping never clears anything: the earlier attempts are
    # judged next. Blocks are recorded in attempt_blockers with the attempt's
    # start time.
    attempt_blockers='[]'
    # Own successful gates of newer attempts found while walking (see the ok
    # verdict); verified and ranked by verify_discovered.
    discovered_ok='[]'
    check_newer_attempt() {
        local repo="$1" job_id="$2" job_attempt="$3" run_id="$4" run_json="$5" gate="$6" related="$7" scoped="${8:-0}"
        local run_attempt run_status k k_status jobs_pages verdict subject run_key
        run_key="$(jq -r --arg route "$repo" --argjson id "$run_id" "$RUN_KEY_JQ"' .id = $id | run_key($route)' <<<"$run_json")" \
            || die "could not identify GitHub Actions run $run_id. Pass --skip-ci-gate to override knowingly."
        run_attempt="$(jq -r '.run_attempt // empty' <<<"$run_json")" || run_attempt=""
        case "$run_attempt" in
            ''|*[!0-9]*) die "GitHub Actions run $run_id has no usable run_attempt, so a newer attempt of job $job_id cannot be ruled out. Pass --skip-ci-gate to override knowingly." ;;
        esac
        [ "$run_attempt" -gt "$job_attempt" ] || return 0
        [ $(( run_attempt - job_attempt )) -le "$MAX_ATTEMPT_LOOKUPS" ] \
            || die "GitHub Actions run $run_id has more than $MAX_ATTEMPT_LOOKUPS attempts after job $job_id's; not checking them all. Pass --skip-ci-gate to override knowingly."
        run_status="$(jq -r '.status // "unknown"' <<<"$run_json")"
        k="$run_attempt"
        while [ "$k" -gt "$job_attempt" ]; do
            jobs_pages="$(gh api -X GET --paginate "repos/${repo}/actions/runs/${run_id}/attempts/${k}/jobs" \
                -f per_page=100 2>/dev/null)" \
                || die "could not read the jobs of attempt $k of GitHub Actions run $run_id (GitHub API error; whether it re-runs backend CI is unknown). Pass --skip-ci-gate to override knowingly."
            # Only the run's latest attempt can still be active.
            k_status=completed
            if [ "$k" -eq "$run_attempt" ]; then
                k_status="$run_status"
            fi
            # When attempt k began ("" = unknown): what separates the jobs it
            # ran from the copies of jobs it carried over.
            # A first attempt carries nothing, so its start is not needed.
            attempt_started=""
            if [ "$k" -gt 1 ]; then
                attempt_start "$repo" "$run_id" "$k" "$run_json" "attempt $k of GitHub Actions run $run_id" soft
            fi
            verdict="$(printf '%s' "$jobs_pages" | jq -cs --argjson k "$k" --arg astart "$attempt_started" \
                --arg sha "$sha" --arg gate "$gate" --arg related "$related" \
                --arg status "$k_status" --arg scoped "$scoped" --arg run "$run_id" \
                --arg detect "$PR_GATE_DETECT_JOB" --arg call "$PR_GATE_BACKEND_CALL_JOB" \
                --arg agg "$PR_GATE_BACKEND_AGGREGATE" '
                # A re-run attempt lists every job of the run. A job it did
                # not re-run is a copy: new id, the run_attempt of this attempt,
                # but the started_at and completed_at of when it really ran,
                # before this attempt began. Those times are the only thing
                # that tells a carried job from one the attempt ran, so:
                # carried = completed, not skipped, and finished before the
                # attempt began (never in a first attempt); current =
                # everything else, including any job that has not completed,
                # whatever start it reports. GitHub gives a skipped job fresh
                # times in every attempt, so a skipped job is always current
                # and shows no work of its own. Carried jobs never clear
                # current backend work.
                def carried_job: $k > 1 and .status == "completed" and .conclusion != "skipped"
                    and ((.completed_at // "") != "") and .completed_at < $astart;
                [ .[] | (.jobs // [])[] ] as $jobs
                | [ $jobs[] | select(carried_job | not) ] as $cur
                | [ $jobs[] | select(carried_job) ] as $carried
                # Every job of this attempt under the exact gate name and commit
                # (normally one). Several with different outcomes are never
                # ranked by id: any one that is not a success blocks.
                | [ $cur[] | select(.name == $gate and .head_sha == $sha) ] as $gatejobs
                | [ $cur[] | select(.conclusion != "skipped" and ((.name // "") | startswith($related))) ] as $backend
                | def named($xs; $n): [ $xs[] | select(.name == $n) ];
                  # Non-empty, and every entry completed with conclusion $c.
                  def all_done($xs; $c): ($xs | length) > 0
                      and all($xs[]; .status == "completed" and .conclusion == $c);
                  def agg_steps($n): [ named($cur; $agg)[] | (.steps // [])[] | select(.name == $n) ];
                  # Proof only from jobs of this commit that name their attempt:
                  # a missing or other head_sha, or a missing run_attempt
                  # (which otherwise counts as current), is never proof.
                  def this_attempt($xs): all($xs[]; .head_sha == $sha
                      and (.run_attempt | type) == "number" and .run_attempt == $k);
                  def this_commit: all($jobs[]; .head_sha == $sha);
                  # no_backend_scope: this attempt itself demonstrably decided
                  # that the commit needs no backend CI. Area detection and the
                  # aggregate both ran in it and succeeded, nothing backend was
                  # carried over, and the backend call was deliberately not
                  # made: either the "Backend CI" call posted only skipped
                  # (current pr-gate.yml), or, in the older pr-gate.yml that
                  # had no call, the aggregate detected no backend change,
                  # skipped its wait for the gate and took its no-backend step.
                  # Any disagreeing step, a missing piece, or a failed,
                  # cancelled or unfinished one is not proof.
                  def no_backend_scope:
                      $scoped == "1"
                      and this_commit
                      and this_attempt(named($cur; $detect) + named($cur; $agg) + named($cur; $call))
                      and all_done(named($cur; $detect); "success")
                      and all_done(named($cur; $agg); "success")
                      and ([ $carried[] | select((.name // "") | startswith($related)) ] | length) == 0
                      and (any(agg_steps("Wait for Backend CI Status Gate")[]; .conclusion != "skipped")
                           or any(agg_steps("No backend-relevant changes")[]; .conclusion != "success")
                           or any(agg_steps("Detect backend-relevant changes")[]; .conclusion != "success")
                           | not)
                      and (if (named($cur; $call) | length) > 0 then all_done(named($cur; $call); "skipped")
                           else all_done(agg_steps("Detect backend-relevant changes"); "success")
                                and all_done(agg_steps("Wait for Backend CI Status Gate"); "skipped")
                                and all_done(agg_steps("No backend-relevant changes"); "success") end);
                  # A selective re-run that re-ran neither detection nor the
                  # aggregate: the scope was settled by the earlier attempt it
                  # carried them from, which is judged next on its own
                  # evidence. A skipped backend call says nothing here (it is
                  # listed as current in every attempt); one that is not
                  # skipped is not a selective re-run.
                  def carried_scope:
                      $scoped == "1"
                      and this_commit
                      and ((named($cur; $detect) + named($cur; $agg)) | length) == 0
                      and all(named($cur; $call)[]; .status == "completed" and .conclusion == "skipped")
                      and all_done(named($carried; $detect); "success")
                      and all_done(named($carried; $agg); "success");
                  # An own gate settles the attempt only with complete identity:
                  # a valid positive id, the exact name and commit, an explicit
                  # run_attempt equal to this attempt, a run_id that is absent
                  # (the attempt-scoped endpoint names the run) or equal to it,
                  # and a completed success. A missing attempt or a conflicting
                  # run blocks; it never establishes a success.
                  def own_gate_ok($j): ($j.id | type) == "number" and $j.id > 0 and $j.id == ($j.id | floor)
                      and $j.name == $gate and $j.head_sha == $sha
                      and ($j.run_attempt | type) == "number" and $j.run_attempt == $k and $k > 0
                      and ($j.run_id == null or (($j.run_id | tostring) == $run))
                      and $j.status == "completed" and $j.conclusion == "success";
                  # Without the start of this attempt nothing separates its own
                  # jobs from carried copies.
                  if $k > 1 and $astart == "" then
                      {v: "block", at: $k, pending: false, job: null,
                       why: "when it started could not be read, so which jobs it ran and which it carried over is unknown"}
                  elif ($gatejobs | length) > 0 then
                      ([ $gatejobs[] | select(own_gate_ok(.) | not) ] | first) as $badgate
                      | (if $badgate == null and ($gatejobs | length) == 1 then {v: "ok", id: $gatejobs[0].id}
                         elif $badgate == null then {v: "block", at: $k,
                             why: "it lists \($gatejobs | length) own gate jobs (\([ $gatejobs[] | .id | tostring ] | join(", "))), so which one decides is unknown"}
                         # Still pending: the sole own gate job of this still
                         # active attempt, with that attempt and run, has not
                         # completed. Only this blocker can later be retired,
                         # by verified success of exactly that job
                         # (retire_settled_blocker); a completed non-success
                         # is final.
                         else {v: "block", at: $k,
                               pending: (($gatejobs | length) == 1 and $status != "completed"
                                   and $badgate.status != "completed"
                                   and ($badgate.id | type) == "number"
                                   and ($badgate.run_attempt | type) == "number" and $badgate.run_attempt == $k
                                   and ($badgate.run_id == null or (($badgate.run_id | tostring) == $run))),
                               job: $badgate.id,
                             why: "its gate job \($badgate.id) is status \($badgate.status // "unknown"), conclusion \($badgate.conclusion // "pending")\(if ($badgate.run_attempt | type) != "number" then ", with no run_attempt" elif $badgate.run_attempt != $k then "" elif ($badgate.run_id != null and (($badgate.run_id | tostring) != $run)) then ", from another run (\($badgate.run_id))" else "" end)"} end)
                  elif ($backend | length) > 0 then
                      {v: "block", at: $k, pending: ($status != "completed"), job: null,
                       why: "it re-runs backend jobs and its own gate has not posted a completed success (attempt status \($status))"}
                  # No backend work of its own. Only a carried-over gate shows
                  # backend validation was outside this attempt (a selective
                  # re-run); then the earlier attempts are checked next, so a
                  # carried gate from an intermediate attempt is judged in that
                  # attempt. Without it the scope is unknown, whether the
                  # attempt is still at change detection or completed after
                  # detection failed or was cancelled (the backend call then
                  # never starts): keep waiting / refuse.
                  elif any($carried[]; .name == $gate and .head_sha == $sha) then {v: "next"}
                  elif no_backend_scope then {v: "next", note: "needed no backend CI (area detection succeeded and backend CI was deliberately skipped)"}
                  elif carried_scope then {v: "next"}
                  else {v: "block", at: $k, pending: ($status != "completed"), job: null,
                        why: "it ran no backend job and carried no gate over, so its backend scope is unknown (attempt status \($status))"} end')" \
                || die "could not parse the jobs of attempt $k of GitHub Actions run $run_id. Pass --skip-ci-gate to override knowingly."
            case "$(jq -r '.v' <<<"$verdict")" in
                ok)
                    # This attempt's own gate passed: it supersedes blockers
                    # recorded earlier for older attempts of the same run.
                    attempt_blockers="$(jq -c --arg run "$run_key" --argjson k "$k" \
                        '[ .[] | select(.run != $run or .at >= $k) ]' <<<"$attempt_blockers")"
                    # It is also passing evidence of its own, possibly newer than
                    # every posted gate: verify_discovered checks it against the
                    # exact check run and Actions job before it is ranked.
                    discovered_ok="$(jq -c --arg route "$repo" --arg run "$run_id" --arg key "$run_key" \
                        --argjson k "$k" --argjson job "$(jq '.id' <<<"$verdict")" --arg gate "$gate" \
                        --argjson r "$run_json" \
                        '. + [{route: $route, run: $run, key: $key, attempt: $k, job: $job, gate: $gate, run_json: $r}]' \
                        <<<"$discovered_ok")" \
                        || die "could not record attempt $k of GitHub Actions run $run_id. Pass --skip-ci-gate to override knowingly."
                    return 0 ;;
                next)
                    if [ -n "$(jq -r '.note // empty' <<<"$verdict")" ]; then
                        echo "ci gate:   attempt $k of GitHub Actions run $run_id $(jq -r '.note' <<<"$verdict"); its earlier attempts still count, but it is no evidence itself"
                    fi
                    k=$(( k - 1 )) ;;
                *)
                    if [ "$job_id" = 0 ] && [ "$job_attempt" = 0 ]; then
                        subject="GitHub Actions run $run_id on $sha has posted no \"$gate\" check yet, and its"
                    elif [ "$job_id" = 0 ]; then
                        subject="GitHub Actions run $run_id on $sha now lists attempts after attempt $job_attempt, which was already checked, and its"
                    else
                        subject="\"$gate\" job $job_id on $sha is from attempt $job_attempt of GitHub Actions run $run_id, but newer"
                    fi
                    # Ordered by the blocking attempt's own start: the run's
                    # for its latest attempt, else one cached attempt lookup
                    # ("" = unknown, which always blocks).
                    attempt_start "$repo" "$run_id" "$k" "$run_json" "attempt $k of GitHub Actions run $run_id" soft
                    attempt_blockers="$(jq -c --argjson k "$k" --arg run "$run_key" --arg since "$attempt_started" --arg msg \
                        "$subject attempt $k has not cleared backend CI: $(jq -r '.why' <<<"$verdict")" \
                        --argjson v "$verdict" \
                        '. + [{run: $run, at: $k, since: $since, msg: $msg,
                               pending: ($v.pending == true), job: (if $v.pending == true then $v.job else null end)}]' \
                        <<<"$attempt_blockers")"
                    return 0 ;;
            esac
        done
    }

    # discover_newer_runs WORKFLOW_FILE GATE RELATED_PREFIX
    # Trusted upstream runs of WORKFLOW_FILE on this exact commit (one
    # server-filtered page) whose listed run_attempt is above the highest
    # attempt already examined for that run (seen_attempts; 0 for a run no
    # seen gate job belongs to) and whose latest attempt did not start before
    # the run attempt owning the chosen gate ($gate_ref; when that is
    # unknown, every such run is walked). Only the attempts after the examined
    # one are walked, so an unseen run is walked from its first attempt, and
    # a re-run of a seen run that its earlier lookup did not show yet blocks
    # like any newer attempt. The listing itself is the run metadata used:
    # it is fresher than the cached run.
    discover_newer_runs() {
        local workflow="$1" gate="$2" related="$3" scoped="${4:-0}" runs_json picked rid examined
        runs_json="$(gh api -X GET "repos/${UPSTREAM_REPO}/actions/workflows/${workflow}/runs" \
            -f head_sha="$sha" -f per_page="$MAX_DISCOVERED_RUNS" 2>/dev/null)" \
            || die "could not list $workflow runs of $UPSTREAM_REPO for $sha (GitHub API error; a newer run cannot be ruled out). Pass --skip-ci-gate to override knowingly."
        picked="$(printf '%s' "$runs_json" | jq -c --arg path ".github/workflows/$workflow" --arg sha "$sha" \
            --arg repo "$UPSTREAM_REPO" --argjson seen "$seen_attempts" --arg started "$gate_ref" \
            --argjson max "$MAX_DISCOVERED_RUNS" "$TRUSTED_RUN_JQ$RUN_KEY_JQ"'
            if (.total_count // 0) > $max or ((.workflow_runs // []) | length) > $max then "overflow"
            else [ (.workflow_runs // [])[]
                   | select(trusted_run($path; $sha; $repo))
                   | . + {examined: ($seen[run_key($repo)] // 0)}
                   # A listed run_attempt that is not a number is passed on, and
                   # check_newer_attempt refuses it.
                   | select((.run_attempt | type) != "number" or .run_attempt > .examined)
                   | select($started == "" or (.run_started_at // "") == "" or .run_started_at >= $started) ]
            end')" \
            || die "could not parse the $workflow runs GitHub returned for $sha. Pass --skip-ci-gate to override knowingly."
        [ "$picked" != '"overflow"' ] \
            || die "$UPSTREAM_REPO has more than $MAX_DISCOVERED_RUNS $workflow runs for $sha; not checking them all. Pass --skip-ci-gate to override knowingly."
        for rid in $(jq -r '.[].id' <<<"$picked"); do
            case "$rid" in ''|*[!0-9]*) die "a $workflow run for $sha has no usable id. Pass --skip-ci-gate to override knowingly." ;; esac
            run_json="$(jq -c --argjson id "$rid" '.[] | select(.id == $id) | del(.examined)' <<<"$picked")"
            examined="$(jq -r --argjson id "$rid" '.[] | select(.id == $id) | .examined' <<<"$picked")"
            check_newer_attempt "$UPSTREAM_REPO" 0 "$examined" "$rid" "$run_json" "$gate" "$related" "$scoped"
            mark_examined "$UPSTREAM_REPO" "$rid" "$run_json"
        done
    }

    # retire_settled_blocker GATE_ID: called only once GATE_ID is verified
    # passing evidence (its check run a completed GitHub Actions success and
    # its Actions job that run and attempt's completed success, as recorded
    # in gate_owner). A blocker recorded while that same attempt was still
    # pending (the same run key and attempt; its sole own gate job was that
    # very id, or it had posted no gate job yet) is stale and is dropped.
    # Blockers of other runs, of other (newer) attempts, completed failures
    # and ambiguous ones (several own gate jobs, missing or conflicting
    # identity) are never touched.
    retire_settled_blocker() {
        local owner before
        owner="$(jq -c --arg id "$1" '.[$id] // empty' <<<"$gate_owner")"
        [ -n "$owner" ] || return 0
        before="$(jq -r 'length' <<<"$attempt_blockers")"
        attempt_blockers="$(jq -c --argjson o "$owner" --argjson id "$1" '
            [ .[] | select((.pending == true and .run == $o.key and .at == $o.attempt
                            and (.job == null or .job == $id)) | not) ]' <<<"$attempt_blockers")" \
            || die "could not reconcile the blockers of GitHub Actions run $(jq -r '.run' <<<"$owner"). Pass --skip-ci-gate to override knowingly."
        if [ "$(jq -r 'length' <<<"$attempt_blockers")" != "$before" ]; then
            echo "ci gate:   attempt $(jq -r '.attempt' <<<"$owner") of GitHub Actions run $(jq -r '.run' <<<"$owner") was pending, but its own gate job $1 is now a verified success; its earlier blocker is retired"
        fi
    }

    # verify_discovered: the own successful gates that newer attempts reported
    # while walking (discovered_ok) and that are not already posted gates
    # enter the final ranking only once they are correlated with GitHub's own
    # records: the run is trusted (pr-gate.yml or backend-ci.yml of
    # $UPSTREAM_REPO on this commit as listed, or the checkout's run already
    # looked up); exactly one completed successful check run with that id
    # and exact name, posted by GitHub Actions for this commit, is in a fresh
    # exact-name listing of the gate's own repository (the reusable gate in
    # $UPSTREAM_REPO, the standalone gate in the checkout's repository; one
    # listing per name); its Actions job there names this commit, the exact
    # name, the walked run and attempt, and completed with success; and a
    # run listed upstream is the same run (repository and id) as in the
    # checkout's repository. Anything that fails or cannot be read is no
    # evidence (it never blocks by itself; blockers come from the walk).
    refreshed_checks='{}'
    # Discovered successes that failed their cross-check: never promoted,
    # also not through reconcile_refreshed.
    rejected_ids='[]'
    verify_discovered() {
        local n i c job gate run k croute ckey crun scope wf trusted rkey pages list check job_json okv rj skey what prev
        n="$(jq -r 'length' <<<"$discovered_ok")"
        i=0
        while [ "$i" -lt "$n" ]; do
            c="$(jq -c --argjson i "$i" '.[$i]' <<<"$discovered_ok")"
            i=$(( i + 1 ))
            job="$(jq -r '.job' <<<"$c")"
            case "$job" in ''|*[!0-9]*) continue ;; esac
            gate="$(jq -r '.gate' <<<"$c")"
            run="$(jq -r '.run' <<<"$c")"
            k="$(jq -r '.attempt' <<<"$c")"
            croute="$(jq -r '.route' <<<"$c")"
            ckey="$(jq -r '.key' <<<"$c")"
            crun="$(jq -c '.run_json' <<<"$c")"
            # Confirmed ineligible, or already a posted gate with passing
            # evidence (a completed success whose Actions job, if checked,
            # passed): nothing to add. A posted gate that was pending, failed
            # or unconfirmed is refreshed and verified like a new one; its
            # verified result replaces the earlier one (same id, never a
            # second entry).
            if jq -e --argjson id "$job" 'index($id) != null' <<<"$ineligible_ids" >/dev/null; then
                continue
            fi
            prev="$(jq -c --argjson id "$job" '[ .[] | select(.id == $id) ] | first // empty' <<<"$gate_runs")"
            if [ -n "$prev" ] && [ "$(jq -r --argjson fb "$fallback_info" '
                .status == "completed" and .conclusion == "success"
                and (($fb[(.id | tostring)] // null) == null or $fb[(.id | tostring)].job_ok == "true")' <<<"$prev")" = "true" ]; then
                continue
            fi
            what="attempt $k of GitHub Actions run $run passed its own \"$gate\" job $job"
            # A posted gate keeps the run and attempt it was traced to: the
            # walk must have found it in exactly that run and attempt.
            if [ -n "$prev" ] && [ "$(jq -r --arg id "$job" --arg key "$ckey" --argjson k "$k" \
                '(.[$id] // null) as $o | $o != null and $o.key == $key and $o.attempt == $k' <<<"$gate_owner")" != "true" ]; then
                echo "ci gate:   $what, but check run $job was traced to another run or attempt; it is no evidence"
                rejected_ids="$(jq -c --argjson id "$job" '. + [$id]' <<<"$rejected_ids")"
                continue
            fi
            if [ "$gate" = "$PR_GATE_BACKEND_GATE_NAME" ]; then
                scope="$UPSTREAM_REPO"
                wf="$PR_GATE_WORKFLOW_PATH"
            else
                scope="{owner}/{repo}"
                wf=".github/workflows/backend-ci.yml"
            fi
            if [ "$croute" = "$UPSTREAM_REPO" ]; then
                trusted="$(jq -r --arg path "$wf" --arg sha "$sha" --arg repo "$UPSTREAM_REPO" \
                    "$TRUSTED_RUN_JQ"' trusted_run($path; $sha; $repo)' <<<"$crun" 2>/dev/null)" || trusted=false
            else
                trusted="$(jq -r --arg sha "$sha" '.head_sha == $sha' <<<"$crun" 2>/dev/null)" || trusted=false
            fi
            if [ "$trusted" != "true" ]; then
                echo "ci gate:   $what, but that run is not a trusted $wf run on $sha; it is no evidence"
                rejected_ids="$(jq -c --argjson id "$job" '. + [$id]' <<<"$rejected_ids")"
                continue
            fi
            rkey="$scope|$gate"
            if ! jq -e --arg k "$rkey" 'has($k)' <<<"$refreshed_checks" >/dev/null; then
                list=""
                if pages="$(gh api -X GET --paginate "repos/${scope}/commits/${sha}/check-runs" \
                    -f check_name="$gate" -f filter=all -f per_page=100 2>/dev/null)"; then
                    # Exact name and commit, any app: reconcile_refreshed reads
                    # the whole snapshot (the standalone gate may come from
                    # another app); a promoted gate must be GitHub Actions'.
                    list="$(printf '%s' "$pages" | jq -cs --arg name "$gate" --arg sha "$sha" '
                        [ .[] | (.check_runs // [])[] | select(.name == $name and .head_sha == $sha) ]' \
                        2>/dev/null)" || list=""
                fi
                refreshed_checks="$(jq -c --arg k "$rkey" --argjson v "${list:-null}" '. + {($k): $v}' <<<"$refreshed_checks")"
            fi
            check="$(jq -c --arg k "$rkey" --argjson id "$job" \
                --arg slug "$GITHUB_ACTIONS_APP_SLUG" --argjson app_id "$GITHUB_ACTIONS_APP_ID" '
                [ (.[$k] // [])[] | select(.id == $id) ]
                | if length == 1 and .[0].app.slug == $slug and .[0].app.id == $app_id then .[0] else empty end' \
                <<<"$refreshed_checks")"
            if [ -z "$check" ] || [ "$(jq -r '.status == "completed" and .conclusion == "success"' <<<"$check")" != "true" ]; then
                echo "ci gate:   $what, but no completed, successful GitHub Actions check run $job named \"$gate\" is posted for $sha in $scope; it is no evidence"
                rejected_ids="$(jq -c --argjson id "$job" '. + [$id]' <<<"$rejected_ids")"
                continue
            fi
            okv=false
            if job_json="$(gh api "repos/${scope}/actions/jobs/${job}" 2>/dev/null)"; then
                okv="$(jq -r --argjson id "$job" --arg sha "$sha" --arg name "$gate" --arg run "$run" --argjson k "$k" '
                    .id == $id and .head_sha == $sha and .name == $name
                    and ((.run_id // "") | tostring) == $run
                    and (.run_attempt | type) == "number" and .run_attempt == $k
                    and .status == "completed" and .conclusion == "success"' <<<"$job_json" 2>/dev/null)" || okv=false
            fi
            if [ "$okv" != "true" ]; then
                echo "ci gate:   $what, but its GitHub Actions job in $scope is not that attempt's completed, successful \"$gate\" job on $sha; it is no evidence"
                rejected_ids="$(jq -c --argjson id "$job" '. + [$id]' <<<"$rejected_ids")"
                continue
            fi
            if [ "$scope" != "$croute" ]; then
                rj="$(jq -c --arg k "$scope|$run" '.[$k] // empty' <<<"$run_cache")"
                [ -n "$rj" ] || rj="$(gh api "repos/${scope}/actions/runs/${run}" 2>/dev/null)" || rj=""
                skey=""
                [ -z "$rj" ] || skey="$(jq -r --arg route "$scope" "$RUN_KEY_JQ"' run_key($route)' <<<"$rj" 2>/dev/null)" || skey=""
                if [ -z "$skey" ] || [ "$skey" != "$ckey" ]; then
                    echo "ci gate:   $what, but run $run in $scope cannot be shown to be that same run; it is no evidence"
                    rejected_ids="$(jq -c --argjson id "$job" '. + [$id]' <<<"$rejected_ids")"
                    continue
                fi
            fi
            record_gate_owner "$job" "$croute" "$run" "$k" "$crun" soft
            gate_runs="$(jq -c --argjson c "$check" 'if any(.[]; .id == $c.id)
                then map(if .id == $c.id then $c else . end) else . + [$c] end' <<<"$gate_runs")"
            if [ "$gate" = "$PR_GATE_BACKEND_GATE_NAME" ]; then
                fallback_info="$(jq -c --arg id "$job" --arg run "$run" \
                    '. + {($id): {run_id: $run, job_ok: "true"}}' <<<"$fallback_info")"
            fi
            if [ -n "$prev" ]; then
                echo "ci gate:   $what (check run verified in $scope); it replaces its earlier status in the ranking"
            else
                echo "ci gate:   $what (check run verified in $scope); it is ranked with the posted gates"
            fi
            retire_settled_blocker "$job"
        done
    }

    # reconcile_refreshed: one pass over the exact-name snapshots that
    # verify_discovered fetched (bounded: at most one per repository and
    # name; no further refresh), so they do not leave older evidence stale.
    # Per row of a snapshot:
    #  - ineligible ids, and successes of rejected discovered gates, stay out;
    #    the reusable name only ever counts from GitHub Actions;
    #  - a known id whose status changed: a change to anything but success is
    #    taken as is (more conservative); a change to success needs its
    #    GitHub Actions job (same run and attempt as recorded, exact name and
    #    commit) to be a completed success, otherwise the earlier evidence is
    #    kept; a standalone gate of another app is taken as reported;
    #  - a new id is held to the initial selection policy: the reusable gate
    #    needs a trusted $PR_GATE_WORKFLOW_PATH run of $UPSTREAM_REPO, the
    #    standalone one its Actions run in the checkout's repository (another
    #    app's is ranked with unknown order). Its run is recorded as
    #    examined and its newer attempts are walked like any posted gate's.
    #    Unknown provenance stops the deploy for a non-success and drops a
    #    success (which can then never authorize).
    # Ids missing from a snapshot, or a snapshot that could not be read, keep
    # their earlier evidence.
    reconcile_refreshed() {
        local rk scope gname n i c id cok prev is_actions job_json je run att rj trusted owner jok examined
        for rk in $(jq -r 'to_entries[] | select(.value != null) | .key | @base64' <<<"$refreshed_checks"); do
            rk="$(printf '%s' "$rk" | base64 -d)"
            scope="${rk%%|*}"
            gname="${rk#*|}"
            n="$(jq -r --arg k "$rk" '.[$k] | length' <<<"$refreshed_checks")"
            i=0
            while [ "$i" -lt "$n" ]; do
                c="$(jq -c --arg k "$rk" --argjson i "$i" '.[$k][$i]' <<<"$refreshed_checks")"
                i=$(( i + 1 ))
                id="$(jq -r '.id // empty' <<<"$c")"
                case "$id" in ''|*[!0-9]*) continue ;; esac
                cok="$(jq -r '.status == "completed" and .conclusion == "success"' <<<"$c")"
                is_actions="$(jq -r --arg slug "$GITHUB_ACTIONS_APP_SLUG" --argjson app_id "$GITHUB_ACTIONS_APP_ID" \
                    '.app.slug == $slug and .app.id == $app_id' <<<"$c")"
                if jq -e --argjson id "$id" 'index($id) != null' <<<"$ineligible_ids" >/dev/null; then continue; fi
                if [ "$cok" = "true" ] && jq -e --argjson id "$id" 'index($id) != null' <<<"$rejected_ids" >/dev/null; then continue; fi
                if [ "$gname" = "$PR_GATE_BACKEND_GATE_NAME" ] && [ "$is_actions" != "true" ]; then continue; fi
                prev="$(jq -c --argjson id "$id" '[ .[] | select(.id == $id) ] | first // empty' <<<"$gate_runs")"
                if [ -n "$prev" ]; then
                    [ "$(jq -r --argjson c "$c" '.status == $c.status and .conclusion == $c.conclusion' <<<"$prev")" != "true" ] || continue
                    if [ "$cok" = "true" ] && [ "$is_actions" = "true" ]; then
                        owner="$(jq -c --arg id "$id" '.[$id] // empty' <<<"$gate_owner")"
                        jok=false
                        if [ -n "$owner" ] && job_json="$(gh api "repos/${scope}/actions/jobs/${id}" 2>/dev/null)"; then
                            jok="$(jq -r --argjson o "$owner" --argjson id "$id" --arg sha "$sha" --arg name "$gname" '
                                .id == $id and .head_sha == $sha and .name == $name
                                and ((.run_id // "") | tostring) == $o.run and .run_attempt == $o.attempt
                                and .status == "completed" and .conclusion == "success"' <<<"$job_json" 2>/dev/null)" || jok=false
                        fi
                        if [ "$jok" != "true" ]; then
                            echo "ci gate:   \"$gname\" check run $id now reports success, but its GitHub Actions job does not confirm it; keeping its earlier status"
                            continue
                        fi
                        fallback_info="$(jq -c --arg id "$id" --argjson o "$owner" \
                            '. + {($id): {run_id: $o.run, job_ok: "true"}}' <<<"$fallback_info")"
                    fi
                    gate_runs="$(jq -c --argjson c "$c" 'map(if .id == $c.id then $c else . end)' <<<"$gate_runs")"
                    echo "ci gate:   \"$gname\" check run $id is now status '$(jq -r '.status // "unknown"' <<<"$c")', conclusion '$(jq -r '.conclusion // "pending"' <<<"$c")' (refreshed)"
                    if [ "$cok" = "true" ] && [ "$is_actions" = "true" ]; then
                        retire_settled_blocker "$id"
                    fi
                    continue
                fi
                # A new row.
                if [ "$is_actions" != "true" ]; then
                    gate_runs="$(jq -c --argjson c "$c" '. + [$c]' <<<"$gate_runs")"
                    echo "ci gate:   \"$gname\" check run $id (not GitHub Actions) appeared on refresh; its order is unknown"
                    continue
                fi
                if ! job_json="$(gh api "repos/${scope}/actions/jobs/${id}" 2>/dev/null)"; then
                    [ "$cok" = "true" ] && continue
                    die "could not read GitHub Actions job $id for \"$gname\", which appeared on refresh (GitHub API error; its provenance is unknown, not ineligible). Pass --skip-ci-gate to override knowingly."
                fi
                je="$(jq -r --arg sha "$sha" --arg name "$gname" '
                    if .head_sha == $sha and .name == $name and ((.run_id // "") | tostring | test("^[0-9]+$"))
                       and (.run_attempt | type) == "number" and .run_attempt >= 1 and .run_attempt == (.run_attempt | floor)
                    then "\(.run_id) \(.run_attempt) \(.status == "completed" and .conclusion == "success")"
                    else "mismatch" end' <<<"$job_json" 2>/dev/null)" || je=""
                if [ "$je" = "mismatch" ] && [ "$gname" = "$PR_GATE_BACKEND_GATE_NAME" ]; then
                    ineligible_ids="$(jq -c --argjson id "$id" '. + [$id]' <<<"$ineligible_ids")"
                    continue
                fi
                if [ -z "$je" ] || [ "$je" = "mismatch" ]; then
                    [ "$cok" = "true" ] && continue
                    die "GitHub Actions job $id for \"$gname\", which appeared on refresh, has no usable run_id or run_attempt. Pass --skip-ci-gate to override knowingly."
                fi
                run="${je%% *}"
                att="${je#* }"
                jok="${att#* }"
                att="${att%% *}"
                rj="$(jq -c --arg k "$scope|$run" '.[$k] // empty' <<<"$run_cache")"
                [ -n "$rj" ] || rj="$(gh api "repos/${scope}/actions/runs/${run}" 2>/dev/null)" || rj=""
                if [ -z "$rj" ] || ! jq -e 'type == "object"' <<<"$rj" >/dev/null 2>&1; then
                    [ "$cok" = "true" ] && continue
                    die "could not read GitHub Actions run $run for job $id, which appeared on refresh (GitHub API error; its provenance is unknown). Pass --skip-ci-gate to override knowingly."
                fi
                run_cache="$(jq -c --arg k "$scope|$run" --argjson r "$rj" '. + {($k): $r}' <<<"$run_cache")"
                if [ "$gname" = "$PR_GATE_BACKEND_GATE_NAME" ]; then
                    trusted="$(jq -r --arg sha "$sha" --arg path "$PR_GATE_WORKFLOW_PATH" --arg repo "$UPSTREAM_REPO" \
                        "$TRUSTED_RUN_JQ"' trusted_run($path; $sha; $repo)' <<<"$rj" 2>/dev/null)" || trusted=false
                    if [ "$trusted" != "true" ]; then
                        ineligible_ids="$(jq -c --argjson id "$id" '. + [$id]' <<<"$ineligible_ids")"
                        continue
                    fi
                fi
                # A copy carried into a later attempt belongs to the attempt
                # that ran it. Unknown: a success is no evidence, anything
                # else stops the deploy.
                producing_attempt "$scope" "$run" "$job_json" "$rj" "\"$gname\" job $id" soft
                if [ -z "$prod_attempt" ]; then
                    [ "$cok" = "true" ] && continue
                    die "could not tell which attempt of GitHub Actions run $run ran \"$gname\" job $id, which appeared on refresh. Pass --skip-ci-gate to override knowingly."
                fi
                att="$prod_attempt"
                # Fresh run history: walk only attempts not examined yet.
                examined="$(jq -r --arg route "$scope" --argjson id "$run" --argjson seen "$seen_attempts" \
                    "$RUN_KEY_JQ"' .id = $id | ($seen[run_key($route)] // 0)' <<<"$rj")"
                mark_examined "$scope" "$run" "$rj"
                walk_scope "$gname" "$rj"
                if [ "$examined" -gt "$att" ]; then
                    check_newer_attempt "$scope" 0 "$examined" "$run" "$rj" "$gname" "$walk_related" "$walk_scoped"
                else
                    check_newer_attempt "$scope" "$id" "$att" "$run" "$rj" "$gname" "$walk_related" "$walk_scoped"
                fi
                record_gate_owner "$id" "$scope" "$run" "$att" "$rj" soft
                gate_runs="$(jq -c --argjson c "$c" '. + [$c]' <<<"$gate_runs")"
                fallback_info="$(jq -c --arg id "$id" --arg run "$run" --arg ok "$jok" \
                    '. + {($id): {run_id: $run, job_ok: $ok}}' <<<"$fallback_info")"
                echo "ci gate:   \"$gname\" check run $id (GitHub Actions run $run, attempt $att) appeared on refresh; it is ranked too"
                if [ "$cok" = "true" ] && [ "$jok" = "true" ]; then
                    retire_settled_blocker "$id"
                fi
            done
        done
    }

    gate_runs='[]'
    for gate_name in "${gate_names[@]}"; do
        gate_repo="{owner}/{repo}"
        if [ "$gate_name" = "$PR_GATE_BACKEND_GATE_NAME" ] && [ "$CI_GATE_NAME_EXPLICIT" -eq 0 ]; then
            gate_repo="$UPSTREAM_REPO"
        fi
        # check_name keeps the answer to this one name instead of every check
        # on the commit; --paginate still follows any further pages.
        gate_pages="$(gh api -X GET --paginate "repos/${gate_repo}/commits/${sha}/check-runs" \
            -f check_name="$gate_name" -f filter=all -f per_page=100 2>/dev/null)" \
            || die "could not read check runs for $sha from GitHub. Is the commit pushed and is \`gh auth status\` ok? Pass --skip-ci-gate to override knowingly."
        # Exact name and exact commit only. The fallback name must also come
        # from the GitHub Actions app; anything else posting it is ignored.
        gate_runs="$(printf '%s' "$gate_pages" | jq -cs \
            --argjson acc "$gate_runs" --arg name "$gate_name" --arg sha "$sha" \
            --arg fallback "$PR_GATE_BACKEND_GATE_NAME" --arg explicit "$CI_GATE_NAME_EXPLICIT" \
            --arg slug "$GITHUB_ACTIONS_APP_SLUG" --argjson app_id "$GITHUB_ACTIONS_APP_ID" '
            $acc + [ .[] | (.check_runs // [])[]
                | select(.name == $name and .head_sha == $sha)
                | select($name != $fallback or $explicit == "1"
                         or (.app.slug == $slug and .app.id == $app_id)) ]')" \
            || die "could not parse the check runs GitHub returned for $sha. Pass --skip-ci-gate to override knowingly."
    done

    # Provenance of each fallback attempt, before ranking. Pending and failed
    # attempts are checked too, so an eligible one still blocks an older
    # success. Ineligible: confirmed by GitHub not to be PR Gate's job on this
    # commit in $UPSTREAM_REPO. Unknown (API or parse error): stop.
    # id -> {run_id, job_ok} for eligible fallback attempts (JSON, not an
    # associative array: macOS still ships bash 3.2).
    fallback_info='{}'
    # run_key (RUN_KEY_JQ) -> the highest attempt of that Actions run already
    # examined (through one of its gate jobs, or by discovery).
    seen_attempts='{}'
    mark_examined() {  # REPO RUN_ID RUN_JSON
        seen_attempts="$(jq -c --arg route "$1" --argjson id "$2" --argjson r "$3" "$RUN_KEY_JQ"'
            ($r | .id = $id | run_key($route)) as $k
            | . + {($k): ([.[$k] // 0, ($r.run_attempt // 0)] | max)}' <<<"$seen_attempts")" \
            || die "could not record the attempts of GitHub Actions run $2. Pass --skip-ci-gate to override knowingly."
    }
    # Memoized per run ("REPO|RUN"): several gate jobs can share one run.
    run_cache='{}'
    load_run() {  # REPO RUN_ID GATE_ID WHY_UNKNOWN -> $run_json
        run_json="$(jq -c --arg k "$1|$2" '.[$k] // empty' <<<"$run_cache")"
        [ -z "$run_json" ] || return 0
        run_json="$(gh api "repos/$1/actions/runs/$2" 2>/dev/null)" \
            || die "could not read GitHub Actions run $2 for job $3 (GitHub API error; $4). Pass --skip-ci-gate to override knowingly."
        run_cache="$(jq -c --arg k "$1|$2" --argjson r "$run_json" '. + {($k): $r}' <<<"$run_cache" 2>/dev/null)" \
            || die "could not parse GitHub Actions run $2. Pass --skip-ci-gate to override knowingly."
    }
    # When a run attempt started, memoized per "REPO|RUN|ATTEMPT" ("" =
    # unknown). The latest attempt's start is on the run itself; an earlier
    # attempt's (a gate carried over since, or superseded by a re-run) costs
    # one attempt lookup.
    attempt_starts='{}'
    # SOFT: an unreadable attempt is unknown ("", not cached) instead of fatal.
    attempt_start() {  # REPO RUN_ID ATTEMPT RUN_JSON WHAT [SOFT] -> $attempt_started
        local key="$1|$2|$3" cached attempt_json
        cached="$(jq -r --arg k "$key" 'if has($k) then "=" + .[$k] else "" end' <<<"$attempt_starts")"
        if [ -n "$cached" ]; then
            attempt_started="${cached#=}"
            return 0
        fi
        if [ "$(jq -r '.run_attempt // "" | tostring' <<<"$4")" = "$3" ]; then
            attempt_started="$(jq -r '.run_started_at // ""' <<<"$4")"
        else
            if ! attempt_json="$(gh api "repos/$1/actions/runs/$2/attempts/$3" 2>/dev/null)" \
                || ! attempt_started="$(jq -r '.run_started_at // ""' <<<"$attempt_json" 2>/dev/null)"; then
                attempt_started=""
                [ -n "${6:-}" ] && return 0
                die "could not read the run attempt behind $5 (attempt $3 of GitHub Actions run $2; GitHub API error, so its order against other validations is unknown). Pass --skip-ci-gate to override knowingly."
            fi
        fi
        attempt_starts="$(jq -c --arg k "$key" --arg v "$attempt_started" '. + {($k): $v}' <<<"$attempt_starts")"
    }
    # producing_attempt REPO RUN_ID JOB_JSON RUN_JSON WHAT [SOFT] -> $prod_attempt
    # The attempt that ran a gate job, which is not always the one the jobs
    # API reports: a re-run copies every job it does not re-run into the new
    # attempt, with a new id, a new check run and the new run_attempt, and
    # only started_at and completed_at still say when the job ran. A copy is
    # a completed job that finished before the attempt it is reported under
    # began; its producing attempt is the first one below that began at or
    # before the job started. Every other job belongs to the attempt
    # reported: one in a first attempt (nothing is carried into it), one that
    # has not completed or has no times, a skipped one (GitHub gives it fresh
    # times in every attempt), and one that finished after its attempt
    # began. Unknown (an attempt start that cannot be read, or a copy that
    # started before every attempt checked): fatal, or "" with SOFT. A copy
    # never counts as newer than the validation it was copied from.
    producing_attempt() {
        local n st done_at p
        n="$(jq -r '.run_attempt' <<<"$3")"
        prod_attempt="$n"
        [ "$n" -gt 1 ] || return 0
        done_at="$(jq -r 'if .status == "completed" and .conclusion != "skipped"
            then (.completed_at // "") else "" end' <<<"$3")"
        [ -n "$done_at" ] || return 0
        st="$(jq -r '.started_at // ""' <<<"$3")"
        attempt_start "$1" "$2" "$n" "$4" "$5" "${6:-}"
        if [ -n "$attempt_started" ] && [ ! "$attempt_started" \> "$done_at" ]; then
            return 0
        fi
        p=$(( n - 1 ))
        while [ -n "$attempt_started" ] && [ -n "$st" ] && [ "$p" -ge 1 ] \
            && [ $(( n - p )) -le "$MAX_ATTEMPT_LOOKUPS" ]; do
            attempt_start "$1" "$2" "$p" "$4" "$5" "${6:-}"
            [ -n "$attempt_started" ] || break
            if [ ! "$attempt_started" \> "$st" ]; then
                prod_attempt="$p"
                return 0
            fi
            p=$(( p - 1 ))
        done
        prod_attempt=""
        [ -n "${6:-}" ] && return 0
        die "could not tell which attempt of GitHub Actions run $2 ran $5 (it started at ${st:-an unknown time} and finished at $done_at; an attempt start is unreadable, or none of the attempts checked began by then). Pass --skip-ci-gate to override knowingly."
    }
    # gate id -> the Actions run and attempt that produced it, with that
    # attempt's start (used below to order gates of different runs, and the
    # chosen gate against runs and attempts that have posted no gate).
    gate_owner='{}'
    # The run is identified by RUN_KEY_JQ, so one run seen through two routes
    # orders its attempts by number, and runs of different repositories never
    # do. SOFT: an unreadable attempt start is unknown instead of fatal.
    record_gate_owner() {  # GATE_ID REPO RUN_ID JOB_ATTEMPT RUN_JSON [SOFT]
        attempt_start "$2" "$3" "$4" "$5" "gate job $1" "${6:-}"
        gate_owner="$(jq -c --arg id "$1" --arg route "$2" --argjson runid "$3" --argjson attempt "$4" \
            --arg started "$attempt_started" --argjson r "$5" "$RUN_KEY_JQ"'
            ($r | .id = $runid | run_key($route)) as $key
            | . + {($id): {key: $key, run: ($runid | tostring), attempt: $attempt, started: $started}}' <<<"$gate_owner")" \
            || die "could not record GitHub Actions run $3 for job $1. Pass --skip-ci-gate to override knowingly."
    }
    ineligible_ids='[]'
    if [ "$CI_GATE_NAME_EXPLICIT" -eq 0 ]; then
        fallback_ids="$(printf '%s' "$gate_runs" | jq -r --arg fb "$PR_GATE_BACKEND_GATE_NAME" '.[] | select(.name == $fb) | (.id | tostring)')"
        for gate_id in $fallback_ids; do
            case "$gate_id" in
                ''|*[!0-9]*) die "\"$PR_GATE_BACKEND_GATE_NAME\" for $sha has no usable job id. Pass --skip-ci-gate to override knowingly." ;;
            esac
            # An Actions check run's id is its job id.
            job_json="$(gh api "repos/${UPSTREAM_REPO}/actions/jobs/${gate_id}" 2>/dev/null)" \
                || die "could not read GitHub Actions job $gate_id for \"$PR_GATE_BACKEND_GATE_NAME\" (GitHub API error; its provenance is unknown, not ineligible). Pass --skip-ci-gate to override knowingly."
            job_eval="$(printf '%s' "$job_json" | jq -r --arg sha "$sha" --arg name "$PR_GATE_BACKEND_GATE_NAME" '
                if (.head_sha == $sha and .name == $name and ((.run_id // "") | tostring | test("^[0-9]+$")))
                then "\(.run_id) \(.run_attempt // "unknown") \(.status == "completed" and .conclusion == "success")"
                else "ineligible" end')" \
                || die "could not parse GitHub Actions job $gate_id. Pass --skip-ci-gate to override knowingly."
            if [ "$job_eval" = "ineligible" ]; then
                ineligible_ids="$(jq -c --argjson id "$gate_id" '. + [$id]' <<<"$ineligible_ids")"
                continue
            fi
            run_id="${job_eval%% *}"
            job_attempt="${job_eval#* }"
            job_attempt="${job_attempt%% *}"
            case "$job_attempt" in
                ''|*[!0-9]*) die "GitHub Actions job $gate_id has no usable run_attempt. Pass --skip-ci-gate to override knowingly." ;;
            esac
            load_run "$UPSTREAM_REPO" "$run_id" "$gate_id" "its provenance is unknown, not ineligible"
            run_ok="$(printf '%s' "$run_json" | jq -r --arg sha "$sha" --arg path "$PR_GATE_WORKFLOW_PATH" --arg repo "$UPSTREAM_REPO" \
                "$TRUSTED_RUN_JQ"' trusted_run($path; $sha; $repo)')" \
                || die "could not parse GitHub Actions run $run_id. Pass --skip-ci-gate to override knowingly."
            if [ "$run_ok" != "true" ]; then
                ineligible_ids="$(jq -c --argjson id "$gate_id" '. + [$id]' <<<"$ineligible_ids")"
                continue
            fi
            mark_examined "$UPSTREAM_REPO" "$run_id" "$run_json"
            producing_attempt "$UPSTREAM_REPO" "$run_id" "$job_json" "$run_json" "\"$PR_GATE_BACKEND_GATE_NAME\" job $gate_id"
            job_attempt="$prod_attempt"
            check_newer_attempt "$UPSTREAM_REPO" "$gate_id" "$job_attempt" "$run_id" "$run_json" \
                "$PR_GATE_BACKEND_GATE_NAME" "Backend CI / " 1
            record_gate_owner "$gate_id" "$UPSTREAM_REPO" "$run_id" "$job_attempt" "$run_json"
            fallback_info="$(jq -c --arg id "$gate_id" --arg run "$run_id" --arg ok "${job_eval##* }" \
                '. + {($id): {run_id: $run, job_ok: $ok}}' <<<"$fallback_info")"
        done
    fi
    # The standalone gate on an explicitly allowed non-main checkout (e.g. a
    # manual backend-ci.yml dispatch) gets the same re-run check, looked up in
    # the checkout's repository like its check run. Gates not posted by
    # GitHub Actions have no Actions run and keep the plain check.
    if [ "$nonmain_attempts" -eq 1 ]; then
        standalone_ids="$(printf '%s' "$gate_runs" | jq -r --arg name "$STANDALONE_GATE_NAME" \
            --arg slug "$GITHUB_ACTIONS_APP_SLUG" --argjson app_id "$GITHUB_ACTIONS_APP_ID" '
            .[] | select(.name == $name and .app.slug == $slug and .app.id == $app_id) | (.id | tostring)')"
        for gate_id in $standalone_ids; do
            case "$gate_id" in
                ''|*[!0-9]*) die "\"$STANDALONE_GATE_NAME\" for $sha has no usable job id. Pass --skip-ci-gate to override knowingly." ;;
            esac
            job_json="$(gh api "repos/{owner}/{repo}/actions/jobs/${gate_id}" 2>/dev/null)" \
                || die "could not read GitHub Actions job $gate_id for \"$STANDALONE_GATE_NAME\" (GitHub API error; whether it was re-run is unknown). Pass --skip-ci-gate to override knowingly."
            job_eval="$(printf '%s' "$job_json" | jq -r '
                if ((.run_id // "") | tostring | test("^[0-9]+$")) and ((.run_attempt // "") | tostring | test("^[0-9]+$"))
                then "\(.run_id) \(.run_attempt)" else "unknown" end')" \
                || die "could not parse GitHub Actions job $gate_id. Pass --skip-ci-gate to override knowingly."
            [ "$job_eval" != "unknown" ] || die "GitHub Actions job $gate_id for \"$STANDALONE_GATE_NAME\" has no usable run_id or run_attempt. Pass --skip-ci-gate to override knowingly."
            run_id="${job_eval%% *}"
            load_run "{owner}/{repo}" "$run_id" "$gate_id" "whether it was re-run is unknown"
            mark_examined "{owner}/{repo}" "$run_id" "$run_json"
            producing_attempt "{owner}/{repo}" "$run_id" "$job_json" "$run_json" "\"$STANDALONE_GATE_NAME\" job $gate_id"
            job_attempt="$prod_attempt"
            walk_scope "$STANDALONE_GATE_NAME" "$run_json"
            check_newer_attempt "{owner}/{repo}" "$gate_id" "$job_attempt" "$run_id" "$run_json" \
                "$STANDALONE_GATE_NAME" "$walk_related" "$walk_scoped"
            record_gate_owner "$gate_id" "{owner}/{repo}" "$run_id" "$job_attempt" "$run_json"
        done
    fi
    gate_runs="$(jq -c --argjson bad "$ineligible_ids" '[ .[] | select((.id as $id | $bad | index($id)) | not) ]' <<<"$gate_runs")"
    ineligible_count="$(jq -r 'length' <<<"$ineligible_ids")"
    ineligible_note=""
    if [ "$ineligible_count" -gt 0 ]; then
        ineligible_note=" ($ineligible_count ignored: not a $PR_GATE_WORKFLOW_PATH run of $UPSTREAM_REPO on this commit)"
    fi

    # rank_gates -> $ranking. Gates are ordered by the validation that
    # produced them (gate_owner), never by check-run id, completion time or
    # the gate job's own start: within one Actions run by run_attempt (one
    # attempt does not order its own gates), across runs by when the producing
    # run attempt started. A success is usable only if every gate that is not
    # a success is provably older than it; equal or unknown start times (or a
    # gate without an Actions run) leave the order unknown, and unknown order
    # with a failed or pending gate refuses. A single result, or results that
    # all agree, need no order.
    rank_gates() {
        ranking="$(jq -c --argjson owners "$gate_owner" --argjson fb "$fallback_info" '
            def older($a; $b):
                if $a.key != null and $a.key == $b.key then $a.attempt < $b.attempt
                else $a.started != "" and $b.started != "" and $a.started < $b.started end;
            [ .[] | ($owners[(.id | tostring)] // null) as $o
              # A fallback passes only if its verified Actions job did too.
              | {id, ok: (.status == "completed" and .conclusion == "success"
                          and (($fb[(.id | tostring)] // null) == null
                               or $fb[(.id | tostring)].job_ok == "true")),
                 key: ($o.key // null),
                 attempt: ($o.attempt // null), started: ($o.started // "")} ] as $g
            | [ $g[] | select(.ok) ] as $good
            | [ $g[] | select(.ok | not) ] as $bad
            | [ $good[] | . as $s | select(all($bad[]; older(.; $s))) ] as $usable
            | if ($usable | length) > 0 then
                  # The newest usable success anchors the order below: one no
                  # other usable success is provably newer than, preferring
                  # one with a known attempt start (any usable success is
                  # valid evidence, and only a known start can show that an
                  # unseen run or attempt is older), then the highest id.
                  ([ $usable[] | . as $s | select(any($usable[]; older($s; .)) | not) ]
                   | sort_by([(.started != ""), .id]) | last
                   // ($usable | sort_by([(.started != ""), .id]) | last)) as $c
                  | {usable: true, chosen: $c.id, ref: $c.started}
              else
                  # Report a failed or pending gate that no success is
                  # provably newer than (with inconsistent times, any that
                  # holds a success back), and the successes it is not
                  # provably newer than (none: it is the newest gate).
                  (([ $bad[] | . as $n | select(any($good[]; older($n; .)) | not) ] | sort_by(.id) | last)
                   // ([ $bad[] | . as $n | select(any($good[]; older($n; .) | not)) ] | sort_by(.id) | last)) as $b
                  | [ $good[] | select(older(.; $b) | not) ] as $held
                  | {usable: false, chosen: $b.id, ref: "",
                     unordered: ([ $held[] | select(older($b; .) | not) | .id ]
                                 | if length > 0 then . else [ $held[] | .id ] end | sort)}
              end' <<<"$gate_runs")" \
            || die "could not order the $gate_label check runs for $sha. Pass --skip-ci-gate to override knowingly."
    }
    # apply_ranking: sets gate_latest and gate_ref from $ranking, or refuses.
    apply_ranking() {
        gate_latest="$(jq -c --argjson r "$ranking" '.[] | select(.id == $r.chosen)' <<<"$gate_runs" | head -n 1)"
        gate_ref="$(jq -r '.ref // ""' <<<"$ranking")"
        unordered="$(jq -r '(.unordered // []) | map(tostring) | join(", ")' <<<"$ranking")"
        if [ -n "$unordered" ]; then
            g_name="$(jq -r '.name' <<<"$gate_latest")"
            g_id="$(jq -r '.id' <<<"$gate_latest")"
            die "the $gate_label check run for $sha (\"$g_name\", id $g_id) is status '$(jq -r '.status // "unknown"' <<<"$gate_latest")', conclusion '$(jq -r '.conclusion // "pending"' <<<"$gate_latest")'$(jq -r --arg id "$g_id" 'if (.[$id].job_ok // "true") != "true" then " (its GitHub Actions job is not a completed, successful job)" else "" end' <<<"$fallback_info"), not a completed success, and the run attempt that produced it is not provably older than the one behind passing gate id(s) $unordered (equal, unknown or inconsistent start times). Only a passing gate that is provably newer clears a deploy; pass --skip-ci-gate to override knowingly."
        fi
        if [ "$(jq -r '.usable' <<<"$ranking")" != "true" ]; then
            g_name="$(jq -r '.name' <<<"$gate_latest")"
            g_id="$(jq -r '.id' <<<"$gate_latest")"
            g_status="$(jq -r '.status // "unknown"' <<<"$gate_latest")"
            g_conclusion="$(jq -r '.conclusion // "pending"' <<<"$gate_latest")"
            if [ "$g_status" = "completed" ] && [ "$g_conclusion" = "success" ]; then
                # Raw check says success, but its verified Actions job does not.
                die "GitHub Actions job $g_id behind \"$g_name\" is not a completed, successful job on $sha, and no other $gate_label check run is a usable success. Pass --skip-ci-gate to override knowingly."
            fi
            die "the newest $gate_label check run for $sha (\"$g_name\", id $g_id) is status '$g_status', conclusion '$g_conclusion', not a completed success. Only a passing gate clears a deploy; pass --skip-ci-gate to override knowingly."
        fi
    }

    gate_count="$(printf '%s' "$gate_runs" | jq -r 'length')"
    if [ "$nonmain_attempts" -eq 0 ]; then
        [ "$gate_count" -gt 0 ] || die "no $gate_label check run exists for $sha$ineligible_note. Let CI finish on this commit first, or pass --skip-ci-gate to override knowingly."
        # main, or an explicit CI_GATE_NAME: only that one name. When its
        # results disagree (some success, some not), each one GitHub Actions
        # posted is traced to its producing run attempt in the checkout's
        # repository (job, then run; each read once) and ordered like the
        # non-main gates. Checks of another app have no Actions run: a sole
        # one, or ones that agree, still decide alone; mixed outcomes among
        # them leave the order unknown and refuse.
        mixed="$(jq -r 'any(.[]; .status == "completed" and .conclusion == "success")
            and any(.[]; (.status == "completed" and .conclusion == "success") | not)' <<<"$gate_runs")"
        if [ "$mixed" = "true" ]; then
            actions_ids="$(jq -r --arg slug "$GITHUB_ACTIONS_APP_SLUG" --argjson app_id "$GITHUB_ACTIONS_APP_ID" '
                .[] | select(.app.slug == $slug and .app.id == $app_id) | (.id | tostring)' <<<"$gate_runs")"
            [ "$(printf '%s\n' $actions_ids | grep -c .)" -le "$MAX_RANKED_GATES" ] \
                || die "more than $MAX_RANKED_GATES GitHub Actions \"$CI_GATE_NAME\" check runs with mixed outcomes exist for $sha; not tracing them all. Pass --skip-ci-gate to override knowingly."
            for gate_id in $actions_ids; do
                case "$gate_id" in
                    ''|*[!0-9]*) die "\"$CI_GATE_NAME\" for $sha has no usable job id. Pass --skip-ci-gate to override knowingly." ;;
                esac
                job_json="$(gh api "repos/{owner}/{repo}/actions/jobs/${gate_id}" 2>/dev/null)" \
                    || die "could not read GitHub Actions job $gate_id for \"$CI_GATE_NAME\" (GitHub API error; the validation that produced it, and so its order against the other results, is unknown). Pass --skip-ci-gate to override knowingly."
                job_eval="$(printf '%s' "$job_json" | jq -r --arg sha "$sha" --arg name "$CI_GATE_NAME" '
                    if .head_sha == $sha and .name == $name
                       and ((.run_id // "") | tostring | test("^[0-9]+$"))
                       and (.run_attempt | type) == "number" and .run_attempt >= 1 and .run_attempt == (.run_attempt | floor)
                    then "\(.run_id) \(.run_attempt)" else "unknown" end')" \
                    || die "could not parse GitHub Actions job $gate_id. Pass --skip-ci-gate to override knowingly."
                if [ "$job_eval" = "unknown" ]; then
                    echo "ci gate:   GitHub Actions job $gate_id does not name this commit, \"$CI_GATE_NAME\" and its run attempt; its order is unknown"
                    continue
                fi
                run_id="${job_eval%% *}"
                load_run "{owner}/{repo}" "$run_id" "$gate_id" "the validation that produced it is unknown"
                if [ "$(jq -r --arg sha "$sha" '.head_sha == $sha' <<<"$run_json")" != "true" ]; then
                    echo "ci gate:   GitHub Actions run $run_id behind job $gate_id is not a run of $sha; its order is unknown"
                    continue
                fi
                producing_attempt "{owner}/{repo}" "$run_id" "$job_json" "$run_json" "\"$CI_GATE_NAME\" job $gate_id" soft
                if [ -z "$prod_attempt" ]; then
                    echo "ci gate:   the attempt of GitHub Actions run $run_id that ran job $gate_id cannot be told; its order is unknown"
                    continue
                fi
                record_gate_owner "$gate_id" "{owner}/{repo}" "$run_id" "$prod_attempt" "$run_json" soft
            done
        fi
        rank_gates
        apply_ranking
    else
        # An explicitly allowed non-main checkout. A preliminary ranking of
        # the posted gates only bounds which listed runs are walked: with a
        # usable success, runs whose latest attempt started before the
        # attempt behind it; without one (only failed or pending gates, or
        # none posted), every listed run. Posted failures are not refused
        # yet: they enter the final ranking together with the own successful
        # gates that newer attempts reported while walking (verify_discovered).
        gate_ref=""
        if [ "$gate_count" -gt 0 ]; then
            rank_gates
            if [ "$(jq -r '.usable' <<<"$ranking")" = "true" ]; then
                gate_ref="$(jq -r '.ref // ""' <<<"$ranking")"
            fi
        fi
        # Runs that have not posted a gate yet are found by workflow, not by
        # gate. Order against them is anchored on the producing run attempt
        # of the chosen gate, never the gate job's start (the gate, an
        # aggregate of every backend job, starts only once that validation
        # is done). Unknown: nothing is ordered before it, so every blocker
        # counts and every listed run is walked.
        discover_newer_runs "pr-gate.yml" "$PR_GATE_BACKEND_GATE_NAME" "Backend CI / " 1
        discover_newer_runs "backend-ci.yml" "$STANDALONE_GATE_NAME" ""
        verify_discovered
        reconcile_refreshed
        gate_count="$(printf '%s' "$gate_runs" | jq -r 'length')"
        [ "$gate_count" -gt 0 ] || die "no $gate_label check run exists for $sha$ineligible_note. Let CI finish on this commit first, or pass --skip-ci-gate to override knowingly."
        rank_gates
        apply_ranking
    fi
    gate_name="$(printf '%s' "$gate_latest" | jq -r '.name')"
    gate_status="$(printf '%s' "$gate_latest" | jq -r '.status // "unknown"')"
    gate_conclusion="$(printf '%s' "$gate_latest" | jq -r '.conclusion // "pending"')"
    gate_id="$(printf '%s' "$gate_latest" | jq -r '.id // empty')"
    if [ "$gate_status" != "completed" ] || [ "$gate_conclusion" != "success" ]; then
        die "the newest $gate_label check run for $sha (\"$gate_name\", id ${gate_id:-unknown}) is status '$gate_status', conclusion '$gate_conclusion', not a completed success. Only a passing gate clears a deploy; pass --skip-ci-gate to override knowingly."
    fi

    # A pending, failed or scope-unknown attempt blocks unless the attempt
    # behind the chosen gate demonstrably started after it (both start times
    # known).
    blocker="$(jq -r --arg ref "$gate_ref" '
        [ .[] | select(.since == "" or $ref == "" or ($ref <= .since)) ] | first | .msg // empty' <<<"$attempt_blockers")"
    if [ -n "$blocker" ]; then
        die "$blocker. A newer attempt supersedes an older result until its own gate succeeds; pass --skip-ci-gate to override knowingly."
    fi

    if [ "$gate_name" = "$PR_GATE_BACKEND_GATE_NAME" ] && [ "$CI_GATE_NAME_EXPLICIT" -eq 0 ]; then
        run_id="$(jq -r --arg id "$gate_id" '.[$id].run_id' <<<"$fallback_info")"
        [ "$(jq -r --arg id "$gate_id" '.[$id].job_ok' <<<"$fallback_info")" = "true" ] || die "GitHub Actions job $gate_id behind \"$gate_name\" is not a completed, successful job on $sha. Pass --skip-ci-gate to override knowingly."
        echo "ci gate:   $gate_name = success (GitHub Actions job $gate_id, $PR_GATE_WORKFLOW_PATH run $run_id)"
    else
        echo "ci gate:   $gate_name = success"
    fi
else
    echo "ci gate:   skipped (--skip-ci-gate)"
fi

# --- Stamp, with a trap so the placeholder always comes back. ----------------

restore_stamp() {
    # `git checkout --` restores the exact tracked bytes, which is what keeps
    # `git status` clean afterwards. The printf fallback covers a checkout
    # whose index is unreadable mid-failure.
    git checkout --quiet -- "$STAMP_FILE" 2>/dev/null || printf '%s\n' "$PLACEHOLDER" > "$STAMP_FILE"
}
trap restore_stamp EXIT

printf '%s\n' "$sha" > "$STAMP_FILE"
echo "stamped:   $STAMP_FILE = $(cat "$STAMP_FILE")"

# --- Deploy. -----------------------------------------------------------------

# Always name the target. `railway up` otherwise uploads to whatever this
# directory was last linked to, which may be staging or another project,
# while the health poll below would still watch production.
up_args=(up --ci --project "$RAILWAY_PROJECT" --service "$RAILWAY_SERVICE" --environment "$RAILWAY_ENVIRONMENT")

if [ "$DRY_RUN" -eq 1 ]; then
    echo "dry run:   would run: railway ${up_args[*]}"
    echo "dry run:   would poll ${BACKEND_URL}/health for build.commit_sha == $sha (budget ${DEPLOY_TIMEOUT_SECS}s)"
    restore_stamp
    trap - EXIT
    if [ -n "$(git status --porcelain --untracked-files=all)" ]; then
        die "dry run left the tree dirty; this is a bug in $0"
    fi
    echo "restored:  $STAMP_FILE = $(cat "$STAMP_FILE"); git status clean"
    exit 0
fi

# No identity preflight: a project-scoped RAILWAY_TOKEN can deploy but cannot
# answer `railway whoami`. `railway up` reports a missing or wrong credential
# itself, and the trap restores the stamp when it does.
railway "${up_args[@]}"

# Restore as soon as `railway up` returns; the trap is only the safety net.
restore_stamp
trap - EXIT
echo "restored:  $STAMP_FILE = $(cat "$STAMP_FILE")"

# --- Verify identity, not behaviour (mirrors deploy.yml). --------------------
#
# `railway up --ci` streams the build and exits when the build completes,
# before the new image has passed its healthcheck and taken traffic.
# railway.toml sets restartPolicyType = "ON_FAILURE" with a
# /readiness healthcheck, so a rollout that fails its healthcheck reverts to
# the previous image after this script would otherwise have exited 0. The
# only check that cannot be satisfied by an older image is the commit itself.

SECONDS=0  # the build above already consumed some; the poll gets its full budget
deadline=$(( SECONDS + DEPLOY_TIMEOUT_SECS ))
attempt=0
last_sha=""
last_code=""

while [ "$SECONDS" -lt "$deadline" ]; do
    attempt=$(( attempt + 1 ))
    body="$(mktemp)"
    last_code="$(curl -sS --max-time 20 -o "$body" -w '%{http_code}' "${BACKEND_URL}/health" || true)"
    last_code="${last_code:-000}"

    if [ "$last_code" = "200" ]; then
        # `// empty` also covers a payload with no build key at all, which is
        # what an image predating build stamping returns.
        last_sha="$(jq -r '.build.commit_sha // empty' "$body" 2>/dev/null || true)"
        if [ "$last_sha" = "$sha" ]; then
            rm -f "$body"
            echo "deployed:  ${BACKEND_URL}/health reports commit_sha $sha"
            exit 0
        fi
    fi
    rm -f "$body"

    echo "attempt ${attempt}: status=${last_code} deployed_sha=${last_sha:-(none)} expected=${sha}"
    sleep 15
done

echo "error: deploy did not converge within ${DEPLOY_TIMEOUT_SECS}s. /health last reported status=${last_code} commit_sha=${last_sha:-(none)}, expected ${sha}." >&2
if [ "$last_code" != "200" ]; then
    echo "error: /health never returned 200 (last status ${last_code}). The service is not serving; check the Railway deploy logs for a crashed or unhealthy rollout." >&2
elif [ -z "$last_sha" ]; then
    echo "error: /health answered but carried no commit_sha. Either the rollout reverted to an image predating build stamping, or build-sha.txt did not reach the image." >&2
else
    echo "error: a different commit is serving. The rollout reverted (railway.toml restartPolicyType=ON_FAILURE) or another deploy raced this one." >&2
fi
exit 1
