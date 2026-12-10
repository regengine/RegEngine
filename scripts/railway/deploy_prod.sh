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
# commit must be completed with conclusion success. With --allow-non-main on a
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
            sed -n '2,51p' "$0" | sed 's/^# \{0,1\}//'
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
# Every eligible attempt of every accepted name counts (filter=all). On main
# and with an explicit CI_GATE_NAME the newest one decides, and "newest" is the
# highest check-run id (GitHub assigns ids in creation order). On an
# explicitly allowed non-main checkout the gates are GitHub Actions jobs of
# possibly overlapping validations, and a gate job's id only says when that
# validation finished and posted it. There they are ordered by the validation
# that produced them: within one run by run_attempt (then id), across runs by
# when the producing run attempt started (the run's run_started_at for its
# latest attempt, the attempts API for an earlier one; each run and attempt
# is read once). A success counts only if every posted gate that failed or is
# pending is provably older; an equal or unknown start (or a gate with no
# Actions run) leaves the order unknown and refuses. A genuinely later
# success therefore supersedes an older failure, and an older validation that
# posts its success late cannot mask a newer failed or pending one. The gate
# job's own start is never used: for queued or cancelled jobs it can be null,
# and it only starts once its validation is done.
#
# Re-runs: GitHub keeps an older attempt's check run after the run is
# re-run, and a re-run's gate job (which needs every other backend job) only
# appears once its prerequisites finish. So, on an explicitly allowed
# non-main checkout (CI_GATE_NAME unset), each eligible GitHub Actions gate job
# is compared with its run's latest run_attempt. When the run has a newer
# attempt, the attempts after the job's (attempt numbers are per run, never
# compared across runs) are read newest first from the attempt-scoped jobs
# API, telling the jobs each attempt ran from carried-over ones by their
# run_attempt: an attempt's own gate decides it (success settles it); own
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

    # check_newer_attempt REPO JOB_ID JOB_ATTEMPT RUN_ID RUN_JSON GATE RELATED_PREFIX [SCOPED]
    # (JOB_ID 0 / JOB_ATTEMPT 0: a discovered run none of whose gates was seen.
    # SCOPED=1: a pr-gate.yml run, whose attempts can prove they needed no
    # backend CI; see no_backend_scope below.)
    # Attempt numbers are local to RUN_ID and are only compared within it.
    # Walks RUN_ID's attempts after JOB_ATTEMPT, newest first, using each
    # job's run_attempt to tell jobs the attempt ran from ones it carried over.
    # A current GATE job decides (success settles it, anything else blocks);
    # current backend jobs (RELATED_PREFIX; "" = every job) without a current
    # gate block; an attempt with no backend work is skipped only if it
    # carried the gate over, or (SCOPED) positively proves that it needed no
    # backend CI. Skipping never clears anything: the earlier attempts are
    # judged next. Blocks are recorded in attempt_blockers with the attempt's
    # start time.
    attempt_blockers='[]'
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
            verdict="$(printf '%s' "$jobs_pages" | jq -cs --argjson k "$k" \
                --arg sha "$sha" --arg gate "$gate" --arg related "$related" \
                --arg status "$k_status" --arg scoped "$scoped" \
                --arg detect "$PR_GATE_DETECT_JOB" --arg call "$PR_GATE_BACKEND_CALL_JOB" \
                --arg agg "$PR_GATE_BACKEND_AGGREGATE" '
                # Current = jobs this attempt (re-)ran; a job carried over from an
                # earlier attempt keeps its own run_attempt. A missing
                # run_attempt counts as current. Carried jobs never clear
                # current backend work.
                [ .[] | (.jobs // [])[] ] as $jobs
                | [ $jobs[] | select((.run_attempt // $k) == $k) ] as $cur
                | [ $jobs[] | select((.run_attempt // $k) < $k) ] as $carried
                | ([ $cur[] | select(.name == $gate and .head_sha == $sha) ] | sort_by(.id) | last) as $gatejob
                | [ $cur[] | select((.name // "") | startswith($related)) ] as $backend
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
                  # A selective re-run that re-ran none of those jobs: the scope
                  # was settled by the earlier attempt it carried them from,
                  # which is judged next on its own evidence.
                  def carried_scope:
                      $scoped == "1"
                      and this_commit
                      and ((named($cur; $detect) + named($cur; $agg) + named($cur; $call)) | length) == 0
                      and all_done(named($carried; $detect); "success")
                      and all_done(named($carried; $agg); "success");
                  if $gatejob != null then
                      (if $gatejob.status == "completed" and $gatejob.conclusion == "success" then {v: "ok"}
                       else {v: "block", at: $k,
                             why: "its gate job \($gatejob.id) is status \($gatejob.status // "unknown"), conclusion \($gatejob.conclusion // "pending")"} end)
                  elif ($backend | length) > 0 then
                      {v: "block", at: $k,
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
                  else {v: "block", at: $k,
                        why: "it ran no backend job and carried no gate over, so its backend scope is unknown (attempt status \($status))"} end')" \
                || die "could not parse the jobs of attempt $k of GitHub Actions run $run_id. Pass --skip-ci-gate to override knowingly."
            case "$(jq -r '.v' <<<"$verdict")" in
                ok)
                    # This attempt's own gate passed: it supersedes blockers
                    # recorded earlier for older attempts of the same run.
                    attempt_blockers="$(jq -c --arg run "$run_key" --argjson k "$k" \
                        '[ .[] | select(.run != $run or .at >= $k) ]' <<<"$attempt_blockers")"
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
                        '. + [{run: $run, at: $k, since: $since, msg: $msg}]' <<<"$attempt_blockers")"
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
    # gate id -> the Actions run and attempt that produced it, with that
    # attempt's start (used below to order gates of different runs, and the
    # chosen gate against runs and attempts that have posted no gate).
    gate_owner='{}'
    record_gate_owner() {  # GATE_ID REPO RUN_ID JOB_ATTEMPT RUN_JSON
        attempt_start "$2" "$3" "$4" "$5" "gate job $1"
        gate_owner="$(jq -c --arg id "$1" --arg repo "$2" --arg run "$3" --argjson attempt "$4" \
            --arg started "$attempt_started" \
            '. + {($id): {repo: $repo, run: $run, attempt: $attempt, started: $started}}' <<<"$gate_owner")" \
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
            check_newer_attempt "{owner}/{repo}" "$gate_id" "${job_eval#* }" "$run_id" "$run_json" \
                "$STANDALONE_GATE_NAME" ""
            record_gate_owner "$gate_id" "{owner}/{repo}" "$run_id" "${job_eval#* }" "$run_json"
        done
    fi
    gate_runs="$(jq -c --argjson bad "$ineligible_ids" '[ .[] | select((.id as $id | $bad | index($id)) | not) ]' <<<"$gate_runs")"
    ineligible_count="$(jq -r 'length' <<<"$ineligible_ids")"
    ineligible_note=""
    if [ "$ineligible_count" -gt 0 ]; then
        ineligible_note=" ($ineligible_count ignored: not a $PR_GATE_WORKFLOW_PATH run of $UPSTREAM_REPO on this commit)"
    fi

    gate_count="$(printf '%s' "$gate_runs" | jq -r 'length')"
    [ "$gate_count" -gt 0 ] || die "no $gate_label check run exists for $sha$ineligible_note. Let CI finish on this commit first, or pass --skip-ci-gate to override knowingly."
    if [ "$nonmain_attempts" -eq 0 ]; then
        # main, or an explicit CI_GATE_NAME: one name, and the highest
        # check-run id (GitHub assigns ids in creation order) decides.
        gate_latest="$(printf '%s' "$gate_runs" | jq -c 'sort_by(.id // 0) | last')"
        gate_ref=""
    else
        # An explicitly allowed non-main checkout: gates of different
        # validations are ordered by when the run attempt that produced each
        # one started (recorded in gate_owner), not by check-run id. A gate
        # job's id only says when the gate appeared, after its whole
        # validation; an older validation can post its gate after a newer
        # one already failed. Within one run, attempt numbers order the
        # gates (then ids); they are never compared across runs. A success
        # is usable only if every posted gate that is not a success is
        # provably older than it; equal or unknown start times (or a gate
        # without an Actions run) leave the order unknown, and unknown
        # order with a failed or pending gate refuses.
        ranking="$(jq -c --argjson owners "$gate_owner" --argjson fb "$fallback_info" '
            def older($a; $b):
                if $a.key != null and $a.key == $b.key then [$a.attempt, $a.id] < [$b.attempt, $b.id]
                else $a.started != "" and $b.started != "" and $a.started < $b.started end;
            [ .[] | ($owners[(.id | tostring)] // null) as $o
              # A fallback passes only if its verified Actions job did too.
              | {id, ok: (.status == "completed" and .conclusion == "success"
                          and (($fb[(.id | tostring)] // null) == null
                               or $fb[(.id | tostring)].job_ok == "true")),
                 key: (if $o == null then null else "\($o.repo)|\($o.run)" end),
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
    fi
    gate_name="$(printf '%s' "$gate_latest" | jq -r '.name')"
    gate_status="$(printf '%s' "$gate_latest" | jq -r '.status // "unknown"')"
    gate_conclusion="$(printf '%s' "$gate_latest" | jq -r '.conclusion // "pending"')"
    gate_id="$(printf '%s' "$gate_latest" | jq -r '.id // empty')"
    if [ "$gate_status" != "completed" ] || [ "$gate_conclusion" != "success" ]; then
        die "the newest $gate_label check run for $sha (\"$gate_name\", id ${gate_id:-unknown}) is status '$gate_status', conclusion '$gate_conclusion', not a completed success. Only a passing gate clears a deploy; pass --skip-ci-gate to override knowingly."
    fi

    # Cross-run and cross-attempt order of what has posted no gate is anchored
    # on the same producing run attempt of the chosen gate ($gate_ref), not on
    # the gate job: the gate (an aggregate of every backend job) starts only
    # once that validation is done, so its own start can postdate a newer run
    # that is still validating. Unknown (no Actions run, e.g. a gate from
    # another app, or no timestamp): nothing is ordered before it, so every
    # blocker counts and every listed run is walked.
    # Runs that have not posted a gate yet are found by workflow, not by gate.
    if [ "$nonmain_attempts" -eq 1 ]; then
        discover_newer_runs "pr-gate.yml" "$PR_GATE_BACKEND_GATE_NAME" "Backend CI / " 1
        discover_newer_runs "backend-ci.yml" "$STANDALONE_GATE_NAME" ""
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
