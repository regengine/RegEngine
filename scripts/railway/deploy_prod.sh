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
# when no backend test ran.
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
# The fallback is looked up in, and its run must belong to, this repository
# by name, never the one the checkout's remote resolves to (a fork's own PR
# Gate run would otherwise vouch for itself).
UPSTREAM_REPO="regengine/RegEngine"
GITHUB_ACTIONS_APP_SLUG="github-actions"
GITHUB_ACTIONS_APP_ID=15368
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
            sed -n '2,49p' "$0" | sed 's/^# \{0,1\}//'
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
# Every eligible attempt of every accepted name counts (filter=all), and only
# the newest one decides. "Newest" is the highest check-run id: GitHub assigns
# ids in creation order, so a re-run that failed, is queued or is still
# running supersedes an older success, while an older attempt that never
# started (or started late) cannot outrank a later one. Start times are not
# used: they are null for some cancelled or queued attempts.

if [ "$SKIP_CI_GATE" -eq 0 ]; then
    gate_names=("$CI_GATE_NAME")
    if [ "$CI_GATE_NAME_EXPLICIT" -eq 0 ] && [ "$branch" != "main" ] && [ "$ALLOW_NON_MAIN" -eq 1 ]; then
        gate_names+=("$PR_GATE_BACKEND_GATE_NAME")
    fi
    gate_label="$(printf '"%s" or ' "${gate_names[@]}")"
    gate_label="${gate_label% or }"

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
                then "\(.run_id) \(.status == "completed" and .conclusion == "success")"
                else "ineligible" end')" \
                || die "could not parse GitHub Actions job $gate_id. Pass --skip-ci-gate to override knowingly."
            if [ "$job_eval" = "ineligible" ]; then
                ineligible_ids="$(jq -c --argjson id "$gate_id" '. + [$id]' <<<"$ineligible_ids")"
                continue
            fi
            run_id="${job_eval%% *}"
            run_json="$(gh api "repos/${UPSTREAM_REPO}/actions/runs/${run_id}" 2>/dev/null)" \
                || die "could not read GitHub Actions run $run_id for job $gate_id (GitHub API error; its provenance is unknown, not ineligible). Pass --skip-ci-gate to override knowingly."
            run_ok="$(printf '%s' "$run_json" | jq -r --arg sha "$sha" --arg path "$PR_GATE_WORKFLOW_PATH" --arg repo "$UPSTREAM_REPO" '
                ((.path // "") | sub("@.*$"; "")) == $path
                and .head_sha == $sha
                and ((.repository.full_name // "") | ascii_downcase) == ($repo | ascii_downcase)
                and ((.head_repository.full_name // "") | ascii_downcase) == ($repo | ascii_downcase)')" \
                || die "could not parse GitHub Actions run $run_id. Pass --skip-ci-gate to override knowingly."
            if [ "$run_ok" != "true" ]; then
                ineligible_ids="$(jq -c --argjson id "$gate_id" '. + [$id]' <<<"$ineligible_ids")"
                continue
            fi
            fallback_info="$(jq -c --arg id "$gate_id" --arg run "$run_id" --arg ok "${job_eval#* }" \
                '. + {($id): {run_id: $run, job_ok: $ok}}' <<<"$fallback_info")"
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
    gate_latest="$(printf '%s' "$gate_runs" | jq -c 'sort_by(.id // 0) | last')"
    gate_name="$(printf '%s' "$gate_latest" | jq -r '.name')"
    gate_status="$(printf '%s' "$gate_latest" | jq -r '.status // "unknown"')"
    gate_conclusion="$(printf '%s' "$gate_latest" | jq -r '.conclusion // "pending"')"
    gate_id="$(printf '%s' "$gate_latest" | jq -r '.id // empty')"
    if [ "$gate_status" != "completed" ] || [ "$gate_conclusion" != "success" ]; then
        die "the newest $gate_label check run for $sha (\"$gate_name\", id ${gate_id:-unknown}) is status '$gate_status', conclusion '$gate_conclusion', not a completed success. Only a passing gate clears a deploy; pass --skip-ci-gate to override knowingly."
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
